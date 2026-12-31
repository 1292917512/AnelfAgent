"""请求调度穿过真实模型配置和 Cognee 协议边界，不接触外部服务。"""

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.llm.admission import RequestDeferred, RequestScheduler, maintenance_requests
from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.llm.providers import ProviderError
from agent.llm.retry import Throttle, parse_retry_after
from agent.memory.cognee.chat_routing import resolve_route
from agent.memory.cognee.client import CogneeClient
from agent.memory.cognee.config import CogneeConfig
from agent.memory.cognee.model_requests import HostPermits, WorkerPermits, model_lanes, model_request
from agent.memory.cognee.process import CogneeProcess
from agent.memory.cognee.query_scope import current_query, query_scope


async def test_worker_and_host_share_a_physical_target_and_preserve_unrelated_models(monkeypatch):
    now = 10.0
    scheduler = RequestScheduler(lambda: now)
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: SimpleNamespace(requests=scheduler))
    chat = LLMClientConfig(model="chat", base_url="https://a.invalid/v1/responses", api_key="mock")
    embed = LLMClientConfig(model="vectors", base_url="https://dashscope.aliyuncs.com/api/v1", api_key="test")
    lanes = model_lanes(
        {"llm_model": "openai/responses/chat", "llm_endpoint": "https://a.invalid/v1", "llm_api_key": "mock"},
        {"embedding_model": "openai/vectors", "embedding_endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1",
         "embedding_api_key": "test"},
    )
    assert lanes["chat"] is scheduler.for_config(chat, "chat")
    lane = scheduler.for_config(embed, "embedding")
    assert lanes["embedding"] is lane
    frames: list[dict[str, Any]] = []

    def send(**frame: Any) -> None:
        frames.append(frame)
        host.receive(frame)

    async def grant(ticket: int, delay: float) -> None:
        worker.grant(ticket, delay)

    worker = WorkerPermits(send)
    host = HostPermits(lanes, True, grant)
    with worker.scope(), pytest.raises(RequestDeferred):
        async with model_request("embedding"):
            response = httpx.Response(429, request=httpx.Request("POST", "https://private.invalid"),
                                      headers={"Retry-After": "15"}, json={"message": "private-text"})
            response.raise_for_status()
    host.close()
    assert lane.remaining == 15 and lane.recovering and host.deferred is lane
    assert len(frames) == 2 and "private" not in str(frames)
    with pytest.raises(RequestDeferred):
        async with lane.slot():
            pytest.fail("冷却中不应发送请求")
    for independent in (lanes["chat"], scheduler.lane("embedding", "other", "https://a.invalid", "test"),
                        scheduler.lane("embedding", "vectors", "https://dashscope.aliyuncs.com/compatible-mode/v1", "other")):
        async with independent.slot():
            assert not independent.idle
    now += 15
    async with lane.slot():
        assert lane.recovering
    assert lane.idle and not lane.recovering


@pytest.mark.parametrize(("api", "protocol", "mode"), [
    ("openai", "responses", ""), ("azure", "responses", ""),
    ("anthropic", "auto", "anthropic_tools"), ("ollama", "auto", "json_mode"),
])
def test_route_identity_uses_actual_target_across_protocol_encodings(monkeypatch, api, protocol, mode):
    from unittest.mock import patch

    scheduler = RequestScheduler()
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: SimpleNamespace(requests=scheduler))
    cfg = LLMClientConfig(name="primary", model="org/model", api_type=api, api_key="" if api == "ollama" else "key",
                          base_url="https://gateway.invalid/v1", chat_protocol=protocol)
    # 此处只验证协议与路由编码，不要求安装可选的原厂客户端。
    with patch("importlib.util.find_spec", return_value=object()):
        route = resolve_route(api_type=api, model=cfg.litellm_model, endpoint=cfg.base_url, mode_id=mode, cfg=cfg)
    lanes = model_lanes({"llm_provider": route.provider, "llm_model": route.model, "llm_endpoint": route.endpoint,
                         "llm_api_key": cfg.api_key or "ollama"}, {})
    assert scheduler.for_config(cfg, "chat") is lanes["chat"]


async def test_queued_work_does_not_move_to_another_model_or_outlive_rpc(monkeypatch):
    client = LLMClient(LLMClientConfig(model="before", base_url="https://a.invalid/v1", api_key="mock"))
    lane = client.requests.for_config(client.config, "chat")
    wire = AsyncMock()
    monkeypatch.setattr(client, "_chat_once", wire)
    async with lane.slot():
        with maintenance_requests():
            waiting = asyncio.create_task(client.chat([{"role": "user", "content": "private"}]))
        await asyncio.sleep(0)
        assert not waiting.done()
        client.update_config(model="after")
    with pytest.raises(ProviderError, match="配置已变更"):
        await asyncio.wait_for(waiting, 1)
    wire.assert_not_called()
    assert lane.idle

    async def orphan() -> None:
        async with model_request("chat"):
            pytest.fail("RPC 已结束")

    with WorkerPermits(lambda **frame: pytest.fail("不应再申请名额")).scope():
        late = asyncio.create_task(orphan())
    with pytest.raises(RequestDeferred):
        await asyncio.wait_for(late, 1)


async def test_read_cooldown_rechecks_waiters_and_preserves_lexical_and_cached_channels(monkeypatch, tmp_path):
    scheduler = RequestScheduler(lambda: 10.0)
    vector = scheduler.lane("embedding", "vectors", "url", "key")
    client = CogneeClient(CogneeConfig(data_root=str(tmp_path)))
    client._lanes = {"embedding": vector}
    process = AsyncMock()
    process.call.return_value = []
    client._process = process
    client._worker_revision = client._revision
    monkeypatch.setattr(client, "initialize", AsyncMock(return_value=SimpleNamespace(ready=True)))
    worker = AsyncMock(return_value=process)
    monkeypatch.setattr(client, "_worker", worker)
    async with client._operation_lock:
        waiting = asyncio.create_task(client.recall("cold", query_type="CHUNKS"))
        await asyncio.sleep(0)
        await vector.acquire(background=False)
        vector.release(background=False, success=False, throttle=Throttle(41))
    with pytest.raises(RequestDeferred):
        await asyncio.wait_for(waiting, 1)
    worker.assert_not_awaited()
    async with query_scope():
        scope = current_query.get()
        assert scope is not None
        scope.embedded.add((id(process), "warm"))
        await client.recall("cold", query_type="CHUNKS_LEXICAL")
        await client.recall("warm", query_type="CHUNKS")
        with pytest.raises(RequestDeferred):
            await client.recall("cold", query_type="SUMMARIES")
    with pytest.raises(RequestDeferred):
        await client.recall("warm", query_type="CHUNKS")
    assert process.call.await_count == 2
    process.stop.assert_not_awaited()


async def test_draft_probe_receives_first_rpc_permit_and_shares_retry_after(monkeypatch):
    """首帧就是抽取请求。只替换工作进程的模型调用，双向管道仍需正确收发与退出。"""
    script = """
import os, sys
channel = os.fdopen(os.dup(1), 'w', encoding='utf-8')
os.dup2(2, 1)
sys.stdout = sys.stderr
import httpx
from agent.memory.cognee.worker import main
from agent.memory.cognee.sdk_client import SDKClient
from agent.memory.cognee.model_requests import model_request
async def limited(self, chat):
    async with model_request('chat'):
        httpx.Response(429, request=httpx.Request('POST', 'https://model.invalid'),
                       headers={'Retry-After': '41'}).raise_for_status()
SDKClient.probe_chat = limited
main(channel)
"""
    starts = 0

    async def spawn(worker: CogneeProcess) -> None:
        nonlocal starts
        starts += 1
        await worker._launch(sys.executable, "-u", "-c", script)

    monkeypatch.setattr(CogneeProcess, "_spawn", spawn)
    lane = RequestScheduler(lambda: 10.0).lane("chat", "model", "url", "key")
    async with asyncio.timeout(30):
        for _ in range(2):
            with pytest.raises(RequestDeferred):
                await CogneeProcess.probe_chat({"llm_args": {"timeout": 1}}, lane=lane)
    assert lane.remaining == 41 and not lane.foreground_busy
    assert starts == 1


async def test_foreground_overtakes_maintenance_and_worker_exit_releases_waiters():
    lane = RequestScheduler().lane("chat", "model", "url", "key")
    granted = asyncio.Event()

    async def send(ticket: int, delay: float) -> None:
        granted.set()

    host = HostPermits({"chat": lane}, True, send)
    async with lane.slot():
        host.receive({"permit": 1, "kind": "chat"})
        await asyncio.sleep(0)
        assert not granted.is_set()
        host.close()
        await asyncio.sleep(0)
        host.receive({"permit": 2, "kind": "chat"})
        await asyncio.sleep(0)
        assert not granted.is_set()
    await asyncio.wait_for(granted.wait(), 1)
    # 已经开始的慢抽取不能让主对话等待，也不能被主对话强行取消。
    async with asyncio.timeout(1), lane.slot():
        assert lane.foreground_busy
    assert not lane.idle
    host.close()
    assert lane.idle


async def test_route_churn_keeps_live_worker_and_unowned_cooldown_together():
    now = 10.0
    scheduler = RequestScheduler(lambda: now)
    worker = scheduler.lane("embedding", "shared", "url", "key")
    limited = scheduler.lane("chat", "limited", "url", "key")
    await limited.acquire(background=False)
    limited.release(background=False, success=False, throttle=Throttle(41))
    del limited
    for index in range(140):
        lane = scheduler.lane("embedding", str(index), "url", "key")
        await lane.acquire(background=True)
        lane.release(background=True, success=True)
        now += 0.1
    assert scheduler.lane("embedding", "shared", "url", "key") is worker
    assert scheduler.lane("chat", "limited", "url", "key").remaining == pytest.approx(27)
    assert scheduler.lane("chat", "limited", "url", "other").idle


async def test_concurrent_throttles_keep_longest_deadline_and_only_one_recovery_trial():
    now = 100.0
    lane = RequestScheduler(lambda: now).lane("chat", "model", "url", "")
    await lane.acquire(background=False)
    await lane.acquire(background=False)
    await lane.acquire(background=False)
    lane.release(background=False, success=False, throttle=Throttle(8))
    lane.release(background=False, success=False, throttle=Throttle(3))
    lane.release(background=False, success=True)
    assert lane.remaining == 8
    now += 8
    with maintenance_requests():
        async with lane.slot():
            waiting = asyncio.create_task(lane.acquire(background=True))
            await asyncio.sleep(0)
            assert not waiting.done()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
    assert lane.idle and not lane.recovering
    for value in ("inf", "NaN", "-1"):
        error = httpx.HTTPStatusError("limited", request=httpx.Request("POST", "https://model.invalid"),
                                      response=httpx.Response(429, headers={"Retry-After": value}))
        assert parse_retry_after(error) is None
