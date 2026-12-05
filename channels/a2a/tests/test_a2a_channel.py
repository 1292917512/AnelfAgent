import asyncio
import json

import httpx
from fastapi import FastAPI

from channels._shared.tests.transport import local, request
from channels.a2a import adapter
from channels.a2a.config import A2AConfig


async def test_rpc_lifecycle_client_isolation_and_idempotency(tmp_path, monkeypatch):
    ch = adapter.A2AChannel()
    tokens = {"one": "1" * 24, "two": "2" * 24}
    ch._config = A2AConfig(public_url="https://agent.invalid/api/channels/a2a", client_tokens=json.dumps(tokens))
    await ch.identify()
    app = FastAPI()
    monkeypatch.setattr(adapter, "active", lambda _: ch)
    app.include_router(adapter.build_router())
    async with (
        local(ch, tmp_path) as q,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        await ch.connect_events()

        async def call(method, params, owner="one"):
            return (
                await http.post(
                    "/rpc",
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    headers={"A2A-Version": "1.0", "Authorization": "Bearer " + tokens[owner]},
                )
            ).json()

        assert (await http.post("/rpc", json={})).status_code == 401
        card = (await http.get("/.well-known/agent-card.json")).json()
        assert card["supportedInterfaces"][0]["protocolVersion"] == "1.0"
        config = {"returnImmediately": True}
        data = {
            "message": {"messageId": "a", "role": "ROLE_USER", "parts": [{"text": "hello"}]},
            "configuration": config,
        }
        first = (await call("SendMessage", data))["result"]["task"]
        assert (await call("SendMessage", data))["result"]["task"]["id"] == first["id"]
        assert (await call("GetTask", {"id": first["id"]}, "two"))["error"]["code"] == -32001
        msg = await asyncio.wait_for(q.get(), 1)
        waiting = asyncio.create_task(call("SendMessage", {**data, "configuration": {"historyLength": 1}}))
        result = await ch.forward_message(request("a2a", "one", "done", reply=msg.message_id))
        assert result.success
        task = (await asyncio.wait_for(waiting, 2))["result"]["task"]
        assert task["status"]["state"] == "TASK_STATE_COMPLETED" and len(task["history"]) == 1
        assert (await call("CancelTask", {"id": first["id"]}))["error"]["code"] == -32002
        assert (await call("ListTasks", {}, owner="two"))["result"]["tasks"] == []
        second = (await call("SendMessage", {**data, "message": {**data["message"], "messageId": "b"}}))["result"][
            "task"
        ]
        assert (await call("CancelTask", {"id": second["id"]}))["result"]["status"]["state"] == "TASK_STATE_CANCELED"
        assert not (await ch.forward_message(request("a2a", "one", "late", reply="b"))).success
