"""独占派生索引的 SDK 子进程；父进程退出时丢弃工作区，由快照恢复。

标准输出仅承载 JSON 协议，SDK 输出转到标准错误。凭据只经匿名管道传入。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from filelock import FileLock

from .config import CogneeChatModelConfig, CogneeConfig, CogneeEmbeddingModelConfig
from .model_requests import WorkerPermits
from .process import PROTOCOL_VERSION
from .wire import decode, encode

METHODS = frozenset({"recall", "add", "cognify", "improve", "list_datasets", "list_data", "delete_data",
                     "delete_dataset", "verify_graph_documents", "pipeline_progress", "compact_vector_storage",
                     "inspect_index", "prepare_deletions"})


async def serve(output: TextIO) -> None:
    from agent.llm.network import ensure_model_session

    from .adapters import QueryCache, close_query_cache, query_embeddings
    from .errors import error_details
    from .ladybug_guard import native_restart_port
    from .sdk_client import SDKClient

    client: SDKClient | None = None
    lock: FileLock | None = None
    tasks: set[asyncio.Task[None]] = set()
    closing = False
    query_caches: dict[str, QueryCache] = {}
    permits: dict[int, WorkerPermits] = {}
    ensure_model_session(dedicated=True)

    def abort_native(**_kwargs: Any) -> dict[str, Any]:
        os._exit(70)

    # 子进程是此端口的组合根；失控只丢弃候选区，不重启主服务。
    native_restart_port.set(abort_native)

    def reply(request_id: int, **payload: Any) -> None:
        import psutil

        if "permit" not in payload:
            try:
                payload["written_bytes"] = psutil.Process().io_counters().write_bytes
            except (AttributeError, psutil.Error):
                pass  # 平台没有写入计数；宿主熔断器会明确停用该指标。
        output.write(json.dumps({"protocol": PROTOCOL_VERSION, "id": request_id, **payload}, ensure_ascii=False) + "\n")
        output.flush()

    @contextmanager
    def model_scope(message: dict[str, Any]) -> Iterator[None]:
        """草稿测试和索引工作使用同一请求协议。退出时不再接受迟到的许可。"""
        if not message.get("scheduled"):
            yield
            return
        request_id = message["id"]
        permits[request_id] = WorkerPermits(lambda **frame: reply(request_id, **frame))
        try:
            with permits[request_id].scope():
                yield
        finally:
            permits.pop(request_id, None)

    async def execute(message: dict[str, Any], *, first: bool) -> None:
        nonlocal client, lock, closing
        request_id = message["id"]
        try:
            if message.get("protocol") != PROTOCOL_VERSION:
                raise ValueError("Cognee RPC 协议版本不匹配")
            method = message["method"]
            if first and method in {"initialize", "probe_chat"}:
                # Cognee 导入时按提供商选定 KnowledgeGraph 的字段，其中 Gemini 使用独立结构。
                provider = message["kwargs"]["chat"].get("llm_provider")
                if provider:
                    os.environ["LLM_PROVIDER"] = provider
            result: Any
            if method == "probe_chat" and first:
                with model_scope(message):
                    result = await SDKClient(CogneeConfig()).probe_chat(message["kwargs"]["chat"])
            elif method == "initialize":
                if client is not None:
                    raise ValueError("工作进程只允许初始化一次")
                values = message["kwargs"]["config"]
                values["chat"] = CogneeChatModelConfig(**values["chat"])
                values["embedding"] = CogneeEmbeddingModelConfig(**values["embedding"])
                config = CogneeConfig(**values).normalized()
                lock = FileLock(str(Path(config.absolute_data_root) / ".publication" / "worker.lock"), timeout=0)
                lock.acquire()
                client = SDKClient(config)
                await client.configure_resolved(message["kwargs"]["chat"], message["kwargs"]["embedding"])
                result = client.availability()
            elif method == "close":
                closing = True
                if client is not None:
                    await client.close()
                reply(request_id, result=None)
                # 原生缓存已排空；不执行第三方库的 atexit 关闭顺序。
                os._exit(0)
            elif method == "release_query":
                await close_query_cache(query_caches.pop(message["args"][0], {}))
                result = None
            elif method in METHODS and client is not None and not closing:
                kwargs = decode(message.get("kwargs", {}))
                if method == "recall":
                    for key in ("query_type", "search_type"):
                        if isinstance(kwargs.get(key), str):
                            kwargs[key] = client.search_type(kwargs[key])
                scope = message.get("query_scope", "") if method == "recall" else ""
                if scope and scope not in query_caches and len(query_caches) >= 64:
                    raise RuntimeError("查询缓存会话数量超过边界")
                shared = query_caches.setdefault(scope, {}) if scope else None
                with model_scope(message):
                    async with query_embeddings(shared):
                        result = await getattr(client, method)(*decode(message.get("args", [])), **kwargs)
            else:
                raise ValueError("未初始化或不支持的 Cognee 调用")
            reply(request_id, result=encode(result))
        except Exception as exc:
            cause, message_text = error_details(exc)
            reply(request_id, error=message_text, error_class=cause)
        finally:
            if first and message.get("method") == "probe_chat":
                os._exit(0)

    first = True
    while True:
        line = await asyncio.to_thread(sys.stdin.buffer.readline)
        if not line:
            # EOF 表示宿主已退出；工作区始终有 dirty 标记，禁止继续脱离宿主写入。
            os._exit(0)
        message = json.loads(line)
        if "permit" in message:
            if recipient := permits.get(message["id"]):
                recipient.grant(message["permit"], message["delay"])
            continue
        if first and message.get("method") != "probe_chat":
            await execute(message, first=True)
            first = False
            continue
        # 草稿测试本身就会申请模型名额，读取循环必须能在首个 RPC 结束前接收许可。
        task = asyncio.create_task(execute(message, first=first))
        first = False
        tasks.add(task)
        task.add_done_callback(tasks.discard)


def main(output: TextIO) -> None:
    import psutil

    parent = psutil.Process(os.getppid())

    def watch_parent() -> None:
        while parent.is_running():
            threading.Event().wait(1)
        os._exit(0)

    threading.Thread(target=watch_parent, name="cognee-parent-watch", daemon=True).start()
    os.environ["GRAPH_DATABASE_SUBPROCESS_ENABLED"] = "false"
    os.environ["VECTOR_DB_SUBPROCESS_ENABLED"] = "false"
    asyncio.run(serve(output))
