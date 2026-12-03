import json

import pytest

from agent.workflow.engine import WorkflowEngine
from services.workflow import WorkflowService, WorkflowServiceError


async def test_detail_includes_complete_outputs_declared_steps_and_latest_events(engine: WorkflowEngine) -> None:
    spec = {"name": "example", "steps": [
        {"key": "first", "kind": "ask", "goal": "research"},
        {"key": "next", "kind": "ask", "goal": "summarize", "depends_on": ["first"]},
    ]}
    await engine.journal.create_run("detail-test", "example", json.dumps(spec), "hash", "")
    await engine.journal.admit_node("detail-test", "first", 1, "ask", "hash")
    result = "complete output " * 100
    await engine.journal.settle_node("detail-test", "first", 1, result_text=result, usage={"input_tokens": 12})
    await engine.journal.append_event("detail-test", "run-started")
    first = await engine.run_detail("detail-test")
    assert [e["sequence"] for e in first["events"]] == [0]
    assert not first["events_truncated"]
    for index in range(400):
        await engine.journal.append_event("detail-test", "progress", {"index": index})
    detail = await engine.run_detail("detail-test")
    assert detail["spec"] == spec
    assert detail["nodes"][0]["result"] == result
    assert detail["nodes"][0]["usage"] == {"input_tokens": 12}
    assert detail["events"][0]["sequence"] == 1
    assert detail["events"][-1]["payload"]["index"] == 399
    assert detail["events_truncated"]
    assert not detail["run"]["running"]


async def test_tool_detail_distinguishes_dispatch_reuse_and_a_partial_timeline(engine, monkeypatch) -> None:
    from agent.workflow import tools

    run_id = "review"
    await engine.journal.create_run(run_id, "review", '{"name":"review","steps":[]}', "hash", "")
    for key in ("copied", "notify"):
        await engine.journal.admit_node(run_id, key, 1, "tool", "hash")
    await engine.journal.settle_node(run_id, "copied", 1, result_text="verified", result_origin="earlier/check/1")
    await engine.journal.mark_dispatched(run_id, "notify", 1, replay_safe=False)
    for index in range(41):
        await engine.journal.append_event(run_id, "progress", {"index": index})
    monkeypatch.setattr(tools, "_engine_or_none", lambda: engine)
    detail = json.loads(await tools.workflow_status(run_id))
    nodes = {node["key"]: node for node in detail["nodes"]}
    assert nodes["copied"]["reused_from"] == "earlier/check/1" and "dispatch_evidence" not in nodes["copied"]
    assert nodes["notify"]["dispatch_evidence"] == "intent_only" and not nodes["notify"]["result"]
    assert len(detail["events"]) == 40 and detail["events_truncated"]
    assert len((await engine.run_detail(run_id))["events"]) == 41


def test_validation_works_without_live_runtime() -> None:
    service = WorkflowService()
    result = service.validate({"name": "example", "steps": [
        {"key": "a", "goal": "research"}, {"key": "b", "goal": "summary", "depends_on": ["a"]},
    ]})
    assert result["layers"] == [["a"], ["b"]]
    with pytest.raises(WorkflowServiceError):
        service.validate({"name": "example", "steps": [{"key": "a", "goal": "research", "depend_on": ["x"]}]})
    with pytest.raises(WorkflowServiceError):
        service.validate({"name": "example", "steps": [{"key": "a", "goal": "research", "timeout": -1}]})
