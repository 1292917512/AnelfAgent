"""嵌入协议与响应完整性。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from litellm.types.utils import Embedding

from agent.llm.embeddings import InvalidEmbedding, ordered_embeddings
from agent.llm.llm_client import LLMClient, LLMClientConfig


def test_embedded_rows_require_one_unambiguous_order_and_storable_values() -> None:
    first = {"embedding": [1.0]}
    second = {"embedding": [2.0]}
    indexed = dict(first, index=0)
    assert ordered_embeddings([first, second], 2, 0) == [[1.0], [2.0]]
    assert ordered_embeddings([Embedding(index=1, object="embedding", **second), indexed], 2, 1) == [[1.0], [2.0]]
    for rows in (
        [first], [first, first, first], [indexed, second], [first, indexed], [indexed, indexed],
        [first, {"embedding": []}], [first, {"embedding": [1, 2]}],
        [indexed, dict(second, index=1, text_index=0)],
        *([indexed, dict(second, index=i)] for i in (True, "1", -1, 2)),
        *([first, {"embedding": [v]}] for v in (False, "1", float("nan"), float("inf"), 1e40)),
    ):
        with pytest.raises(InvalidEmbedding):
            ordered_embeddings(rows, 2, 0)
    with pytest.raises(InvalidEmbedding):
        ordered_embeddings([first], 1, 2)


async def test_sdk_aligns_each_batch_and_rejects_changed_space(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LLMClient(LLMClientConfig(model="test", embedding_max_batch=2))
    pair = SimpleNamespace(data=[{"index": 1, "embedding": [2.]}, {"index": 0, "embedding": [1.]}])
    last = SimpleNamespace(data=[{"index": 0, "embedding": [3.]}])
    wider = SimpleNamespace(data=[{"index": 0, "embedding": [3., 4.]}])
    request = AsyncMock(side_effect=[pair, last, pair, wider])
    monkeypatch.setattr("agent.llm.llm_client.litellm.aembedding", request)
    try:
        inputs = ["a", "b", "c"]
        assert await client.embed(inputs) == [[1.], [2.], [3.]]
        assert [call.kwargs["input"] for call in request.await_args_list] == [inputs[:2], inputs[2:]]
        with pytest.raises(InvalidEmbedding, match="维度"):
            await client.embed(inputs)

        def change(**_: object) -> SimpleNamespace:
            client.update_config(embedding_max_batch=1)
            return pair

        request.side_effect = change
        with pytest.raises(InvalidEmbedding, match="配置"):
            await client.embed(inputs)
        assert request.await_count == 5
    finally:
        await client.close()


async def test_native_text_and_image_use_same_batch_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []

    def respond(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["parameters"] == {"dimension": 1}
        key, items = next(iter(body["input"].items()))
        kind, field = ("text", "text_index") if key == "texts" else ("multimodal", "index")
        assert req.url.path.endswith(f"/{kind}-embedding/{kind}-embedding")
        sizes.append(len(items))
        rows = [
            {field: i, "embedding": [float(item if key == "texts" else next(iter(item.values())))]}
            for i, item in enumerate(items)
        ]
        return httpx.Response(200, json={"output": {"embeddings": rows[::-1]}})

    client = LLMClient(LLMClientConfig(
        model="test", base_url="https://gateway.invalid/api/v1", embedding_protocol="dashscope_native",
        embedding_max_batch=2, embedding_dims=1, supports_vision=False,
    ))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        monkeypatch.setattr(client, "_direct_http", lambda: http)
        assert await client.embed(["1", "2", "3"]) == [[1.], [2.], [3.]]
        client.update_config(supports_vision=True)
        assert await client.embed(["1", "2"]) == [[1.], [2.]]
        assert await client.embed_multimodal([{"image": "3"}, {"text": "2"}, {"image": "1"}]) == [[3.], [2.], [1.]]
        assert sizes == [2, 1, 2, 2, 1]
    await client.close()
