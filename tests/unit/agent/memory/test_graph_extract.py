"""graph 关系抽取单元测试：LLM 输出解析（纯函数容错）与 prompt 组装。"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.memory.graph.extract import (
    build_extract_prompt,
    parse_relation_candidates,
    render_material,
)
from agent.storage.data_center import EverythingData
from agent.storage.storage_router import StorageRouter


def test_parse_candidates_happy_path() -> None:
    raw = """
    好的，我来分析：
    [
      {"subject": "user:qq:123", "predicate": "朋友", "object": "person:小明",
       "symmetric": true, "strength": 0.9, "evidence": "他说周末和小明打球"},
      {"subject": "user:qq:123", "predicate": "喜欢", "object": "topic:火锅",
       "strength": 0.8, "evidence": "多次提到每周必吃火锅", "object_label": "火锅"}
    ]
    """
    items = parse_relation_candidates(raw)
    assert len(items) == 2
    assert items[0]["symmetric"] is True
    assert items[1]["strength"] == 0.8


def test_parse_candidates_drops_invalid() -> None:
    raw = """[
      {"subject": "user:qq:1", "predicate": "朋友", "object": "user:qq:2", "evidence": "有证据"},
      {"subject": "user:qq:1", "predicate": "同事", "object": "user:qq:3"},
      {"subject": "非法key", "predicate": "认识", "object": "user:qq:4", "evidence": "x"},
      "垃圾项",
      {"subject": "user:qq:1", "predicate": "", "object": "user:qq:5", "evidence": "x"}
    ]"""
    items = parse_relation_candidates(raw)
    assert len(items) == 1
    assert items[0]["predicate"] == "朋友"


def test_parse_candidates_garbage_returns_empty() -> None:
    assert parse_relation_candidates("") == []
    assert parse_relation_candidates("没有发现任何关系") == []
    assert parse_relation_candidates("[{broken json") == []
    assert parse_relation_candidates('{"not": "array"}') == []


def test_parse_candidates_clamps_strength() -> None:
    raw = '[{"subject": "user:qq:1", "predicate": "喜欢", "object": "topic:酒", "strength": 5.0, "evidence": "x"}]'
    assert parse_relation_candidates(raw)[0]["strength"] == 1.0


def test_build_prompt_escapes_and_fills() -> None:
    prompt = build_extract_prompt("阿辰 (user)", "user:qq:123", "qq", "对话材料")
    assert "user:qq:123" in prompt
    assert '"subject"' in prompt  # JSON 示例的花括号转义正确
    assert "对话材料" in prompt


def test_render_material_keeps_uid_tags() -> None:
    conv = [
        {"role": "user", "content": "[uid:123] 我和小明是同事"},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "   "},
    ]
    material = render_material(conv)
    assert "[uid:123]" in material
    assert "[source_index:0]" in material
    assert "好的" not in material


async def test_profile_and_relations_yield_without_losing_evidence(sqlite, store, monkeypatch):
    from agent.heartbeat.analysis import analyze_entity
    from agent.heartbeat.maintenance import MaintenanceWindow
    from agent.memory.profiles import ProfileWriter

    entities = EverythingData(StorageRouter(sqlite))
    person = await entities.get_anything("room", "123", "qq")
    person.add_conversations_num()
    source = "周末和小明打球，他是我好朋友，我们认识很多年了，经常一起吃饭聊天。我还喜欢游泳。"
    first = await sqlite.insert_conversation(scope_type="group", scope_id="qq:room", role="user", content=source)
    await sqlite.append_conversation(scope_type="user", scope_id="qq:123", role="user", content="另一条私聊")
    await sqlite.append_conversation(scope_type="user", scope_id="qq:123", role="system", content="工具回执")
    pending, replying, generated = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def model(messages, **options):
        calls.append(options)
        assert not options.get("tools") and options["options"]["reasoning_effort"] == "low"
        prompt = messages[0]["content"]
        assert len(messages) == 1 and prompt.count(source) == 1 and "工具回执" not in prompt
        if len(calls) == 1:
            assert prompt.count("另一条私聊") == 1
            return SimpleNamespace(content="## 兴趣爱好\n喜欢游泳")
        pending.set()
        await replying.wait()
        generated.set()
        return SimpleNamespace(content=json.dumps([
            dict(subject="user:qq:123", predicate="朋友", object="person:小明",
                 symmetric=True, strength=0.9, source_index=0, evidence="周末和小明打球"),
            dict(subject="user:qq:123", predicate="喜欢", object="topic:游泳",
                 source_index=0, evidence="我还喜欢游泳"),
        ]))

    async def reply():
        pending.clear()
        replying.set()
        person.add_conversations_num()
        await generated.wait()
        assert (await store.graph.stats())["edges"] == 0

    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: SimpleNamespace(chat_with_fallback=model))
    monkeypatch.setattr("agent.heartbeat.analysis.get_config", lambda key, default: default)
    monkeypatch.setattr("agent.memory.dedup.get_config", lambda key, default: default)
    job = partial(analyze_entity, person, entities, store, minimum=1, limit=40)
    async with asyncio.timeout(5):
        assert await MaintenanceWindow(pending, reply).run(lambda event: job(resume=event), name="test.analysis")
    assert replying.is_set() and person.get_update_conv_num() == 1
    assert len(calls) == 2 and [r["purpose"] for r in calls] == [
        "memory_light_model/心跳·画像维护", "memory_light_model/心跳·关系提取",
    ]
    assert "喜欢游泳" in (await ProfileWriter(entities, store).read(*person.identity_parts))["personality"]
    result = await store.graph.query_relations("user:qq:123")
    assert len(result["edges"]) == 2 and any(edge["symmetric"] for edge in result["edges"])
    for edge in result["edges"]:
        assert edge["origin"] == "heartbeat_extract" and edge["verification"] == "pending"
        evidence = edge["metadata"]["evidence_sources"][0]
        assert evidence["role"] == "user" and evidence["message_id"] == first
        assert evidence["entity"] == "group:qq:room"
    assert await store.graph.edges_for_scopes(["user:qq:123"]) == []


async def test_malformed_maintenance_output_preserves_profile(sqlite, store, monkeypatch):
    from agent.heartbeat.analysis import analyze_entity
    from agent.memory.profiles import ProfileWriter

    entities = EverythingData(StorageRouter(sqlite))
    person = await entities.get_anything(0, "a", "test")
    writer = ProfileWriter(entities, store)
    original = await writer.read(*person.identity_parts)
    await writer.write(*person.identity_parts, "原画像", expected_revision=original["revision"], actor="test")
    await sqlite.append_conversation(scope_type="user", scope_id="test:a", role="user", content="仅有一条来信")
    llm = AsyncMock(return_value="我先去回复别的消息")
    monkeypatch.setattr("agent.heartbeat.analysis.light_llm", llm)
    with pytest.raises(ValueError, match="Markdown"):
        await analyze_entity(person, entities, store, minimum=1, limit=40)
    assert (await writer.read(*person.identity_parts))["personality"] == "原画像"
    assert llm.call_args.args[0].count("仅有一条来信") == 1


@pytest.mark.parametrize("change", ["edit", "recall", "read-only"])
async def test_profile_rechecks_each_source_after_inference(sqlite, store, monkeypatch, change):
    from agent.heartbeat.analysis import analyze_entity
    from agent.memory.access import CapturePaused, sessions_port
    from agent.memory.profiles import ProfileWriter
    from agent.messages.revision import MessageRevision

    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    entities = EverythingData(StorageRouter(sqlite))
    person = await entities.get_anything("room", "user", "test")
    person.add_conversations_num()
    address = {"scope_type": "group", "scope_id": "test:room"}
    await sqlite.append_conversation(**address, role="user", message_id="origin", content="最初的群消息",
                                     trigger_mind=False)

    async def change_during_request(prompt, **kwargs):
        assert "最初的群消息" in prompt
        if change == "read-only":
            await sqlite.sessions.set_mode(person.entity_scope, change)
        else:
            await sqlite.append_conversation(**address, role="user", message_id="origin", content="原话已改动",
                                             revision=MessageRevision(action=change, event_id="event"))
        return "## 近况\n不能依据旧材料更新"

    monkeypatch.setattr("agent.heartbeat.analysis.light_llm", change_during_request)
    with pytest.raises(CapturePaused):
        await analyze_entity(person, entities, store, minimum=1, limit=40)
    assert not (await ProfileWriter(entities, store).read(*person.identity_parts))["personality"]
    assert person.get_update_conv_num() == 1 and (await store.graph.stats())["edges"] == 0
    if change != "read-only":
        rows = await sqlite.fetch_conversation_with_id(**address, for_memory=True)
        assert [r["content"] for r in rows] == (["原话已改动"] if change == "edit" else [])


@pytest.mark.parametrize("source_index,evidence", [
    (1, "模型编造的结论"), (0, "未出现的概括"), (None, "用户原话"), (True, "用户原话"), (0, "未展示的结尾"),
])
async def test_candidate_without_user_quote_cannot_be_persisted(store, source_index, evidence) -> None:
    from agent.memory.graph.extract import store_relation_candidates

    candidates = parse_relation_candidates(json.dumps([{
        "subject": "topic:甲", "predicate": "更名为", "object": "topic:乙",
        "source_index": source_index, "evidence": evidence, "strength": 0.99,
    }]))
    count = await store_relation_candidates(store.graph, candidates, [
        {"role": "user", "content": "用户原话" + "长" * 6000 + "未展示的结尾"},
        {"role": "assistant", "content": "模型编造的结论"},
    ], "user:qq:1")
    assert count == 0
    assert (await store.graph.stats())["edges"] == 0
