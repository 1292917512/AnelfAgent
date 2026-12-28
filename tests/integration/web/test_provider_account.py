"""本机账号授权管理的公开接口，隔离真实数据与云端调用。"""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.llm.llm_manager import LLMManager
from agent.llm.providers import vault
from agent.llm.providers.chatgpt import ChatGPT
from agent.llm.providers.openai_oauth import PLAN
from web.routers import models

ROOT = "/models/providers"
ACCOUNT = ROOT + "/plan/account"
LOCAL = "http://127.0.0.1:8092"


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manager = LLMManager(str(tmp_path / "models.json"))
    monkeypatch.setattr(models._svc, "_manager", lambda: manager)
    monkeypatch.setattr(vault, "vault_root", lambda: tmp_path)
    web = FastAPI()
    web.include_router(models.router)
    return web


def test_signin_and_routing_are_separate(app, monkeypatch):
    catalog = AsyncMock(return_value=[{"id": "demo", "settings": {"supports_tools": True}}])
    monkeypatch.setattr(ChatGPT, "catalog", catalog)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        kinds = http.get("/models/api-types").json()["api_types"]
        spec = next(k for k in kinds if k["value"] == "chatgpt_plan")
        assert spec["account"]["title"] == "ChatGPT"
        assert spec["account"]["builtin_tools"] == ["web_search"]
        assert spec["account"]["disconnect_help_url"].startswith("https://help.openai.com/")
        assert "account" not in next(k for k in kinds if k["value"] == "openai")
        payload = {"id": "plan", "api_type": "chatgpt_plan", "account_enabled": True}
        assert http.post(ROOT, json={**payload, "base_url": "https://example.invalid"}).status_code == 400
        assert http.post(ROOT, json=payload).status_code == 200
        initial = http.get(ROOT).json()[0]
        assert not initial["account_enabled"] and "connection_id" not in initial
        assert http.post(ACCOUNT + "/enable").status_code == 400
        assert http.put(ROOT + "/plan", json={"api_type": "openai"}).status_code == 400
        assert http.post(ACCOUNT + "/login", headers={"Origin": "https://example.invalid"}).status_code == 403
        assert http.get(ACCOUNT, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        driver = models._svc.account("plan")
        assert isinstance(driver, ChatGPT)
        driver.vault.save({"access_token": "private-access", "email": "test@example.invalid", "scope": PLAN})
        status = http.get(ACCOUNT)
        assert status.headers["cache-control"] == "no-store" and status.json()["authorized"]
        assert "private-access" not in status.text
        assert not http.get(ROOT).json()[0]["account_enabled"]
        entry = http.get(ROOT + "/plan/remote-models").json()["models"][0]
        assert entry["id"] == "demo" and not entry["already_added"] and entry["suggested_id"] == "plan/demo"
        catalog.assert_awaited_once()
        assert http.post(
            ROOT + "/plan/models", json={"id": "plan/demo", "model": "demo", **entry["settings"]}
        ).is_success
        assert http.get(ROOT + "/plan/remote-models").json()["models"][0]["already_added"]
        assert http.post(ACCOUNT + "/enable", headers={"Origin": LOCAL}).is_success
        assert not http.get(ROOT + "/plan/models").json()[0]["enabled"]
        config = "/models/config/model?model_id=plan%2Fdemo"
        assert http.put(config, json={"enabled": True}).is_success
        for tools in (["web_search"], []):
            assert http.put(config, json={"builtin_tools": tools}).is_success
            assert http.get(config).json()["builtin_tools"] == tools
        assert http.get("/models/priorities").json()["chat"][0]["enabled"]
        assert http.post(ACCOUNT + "/disable").is_success
        assert not http.get("/models/priorities").json()["chat"][0]["enabled"]
        assert http.get(config).json()["enabled"]
        for path in (config, ROOT, ROOT + "/plan/models", "/models/priorities"):
            response = http.get(path)
            assert "private-access" not in response.text and driver.vault.key not in response.text
        assert http.post(ACCOUNT + "/logout").json()["revoked"] is False
        assert not http.get(ACCOUNT).json()["authorized"]
        assert http.delete(ROOT + "/plan").is_success


def test_remote_account_management_blocked(app):
    with TestClient(app, base_url=LOCAL, client=("192.0.2.1", 8080)) as http:
        assert http.get(ACCOUNT).status_code == 403
        assert http.post(ACCOUNT + "/login").status_code == 403


def test_routing_policy_revision_validation_rollback_and_history(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("key", name="custom", api_key="private-access", base_url="https://private.example.invalid")
    mgr.add_model("key", "key/one", "one")
    mgr.add_provider("plan", api_type="chatgpt_plan")
    mgr.add_model("plan", "plan/one", "one")
    endpoint = "/models/routing"
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        source = http.get(endpoint)
        assert "private-access" not in source.text and "private.example" not in source.text
        snapshot = source.json()
        assert next(p for p in snapshot["purposes"] if p["id"] == "reply")["requires_tools"]
        assert next(p for p in snapshot["providers"] if p["id"] == "plan")["fixed"]
        assert snapshot["policy"] == {"allow_metered_fallback": True, "purposes": {}, "providers": {}}

        def put(policy, revision=snapshot["revision"]):
            return http.put(endpoint, json={"revision": revision, "policy": policy})

        for invalid in (
            {"purposes": {"reply": {"models": ["missing"]}}},
            {"providers": {"missing": {"allow_background": False}}},
            {"providers": {"plan": {"billing": "local"}}},
        ):
            assert put(invalid).status_code == 400
        for invalid in (
            {"purposes": {"unknown": {}}},
            {"purposes": {"task": {"models": ["key/one", "key/one"]}}},
            {"purposes": {"reply": {"effort": "unlimited"}}},
            {"allow_metered_fallback": "true"},
        ):
            assert put(invalid).status_code == 422
        update = {"allow_metered_fallback": False, "purposes": {"reply": {"models": ["key/one"], "effort": "high"}}}
        saved = put(update)
        assert saved.is_success and saved.json()["revision"] != snapshot["revision"]
        assert put({}).status_code == 409
        assert http.get(endpoint).json() == saved.json()
        assert LLMManager(mgr.config_path).routing_settings() == saved.json()

        def fail_write(*args, **kw):
            raise OSError("private disk error")

        monkeypatch.setattr(mgr, "_write_config", fail_write)
        failed = put({}, saved.json()["revision"])
        assert failed.status_code == 503 and "private" not in failed.text
        assert http.get(endpoint).json() == saved.json()
        trace = mgr.route_history.begin("reply")
        trace.attempt(mgr.get_default(), mgr.router.policy)
        trace.builtin = {"builtin_fallback": "tool_only", "builtin_events": ["web_search_call"]}
        trace.complete(error=RuntimeError("private message"))
        recent = http.get(endpoint + "/history")
        assert "private" not in recent.text and recent.headers["cache-control"] == "no-store"
        assert recent.json()["recent"][0]["status"] == "failed"
        assert recent.json()["recent"][0]["steps"][0]["model_id"] == "key/one"
        assert recent.json()["recent"][0]["steps"][0]["builtin_events"] == ["web_search_call"]


def test_key_lifecycle_and_origin_guard(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("key", base_url="https://example.invalid/v1", api_key="example-test-only")
    mgr.add_model("key", "ordinary", "ordinary")
    send = AsyncMock(return_value="ok")
    monkeypatch.setattr(models._svc, "test_connection", send)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        base = ROOT + "/key"
        displayed = http.get(ROOT).json()[0]["api_key"]
        assert displayed and displayed != "example-test-only"
        for target in ("https://other.invalid", "http://example.invalid/v1", "https://example.invalid:8888/v1"):
            patch = {"base_url": target, "api_key": displayed}
            assert http.post("/models/test", json={**patch, "provider_id": "key"}).status_code == 400
            assert http.put(base, json=patch).status_code == 400
        send.assert_not_awaited()
        assert mgr.get_provider("key").base_url == "https://example.invalid/v1"
        same = {"provider_id": "key", "base_url": "https://EXAMPLE.invalid:443/v2", "api_key": ""}
        assert http.post("/models/test", json=same).is_success
        assert send.await_args.args[1] == "example-test-only"
        assert http.put(base, json={"base_url": "https://other.invalid", "api_key": "replacement"}).is_success
        assert mgr.get_client("ordinary").config.api_key == "replacement"
        assert http.put(base, json={"api_key": "new", "clear_api_key": True}).status_code == 400
        assert http.put(base, json={"clear_api_key": True}).is_success
        assert mgr.get_client("ordinary").config.api_key == ""
        assert LLMManager(mgr.config_path).get_provider("key").api_key == ""


def test_logout_removes_session_even_if_model_config_is_read_only(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("plan", api_type="chatgpt_plan")
    driver = models._svc.account("plan")
    driver.vault.save({"access_token": "example-access", "scope": PLAN})
    mgr.update_provider("plan", account_enabled=True)

    def readonly(*args, **kw):
        raise OSError("private error")

    monkeypatch.setattr(mgr, "_write_config", readonly)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        assert http.post(ACCOUNT + "/logout").status_code >= 400
        assert not http.get(ACCOUNT).json()["signed_in"]
        assert "access_token" not in driver.vault.read()


async def test_disabled_credentials_do_not_run_draft_tests(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("normal")
    mgr.add_model("normal", "key/chat", "chat")
    mgr.add_provider("unrelated")
    send = AsyncMock()
    monkeypatch.setattr("agent.llm.llm_client.LLMClient.chat_stream", send)
    assert not (await models._svc.test_chat("unrelated", "key/chat"))["ok"]
    mgr.update_provider("normal", provider_enabled=False)
    assert not (await models._svc.test_chat("normal", "key/chat", draft={"enabled": True}))["ok"]
    mgr.update_provider("normal", provider_enabled=True)
    mgr.update_model("key/chat", enabled=False)
    assert not (await models._svc.test_chat("normal", "key/chat", draft={"enabled": True}))["ok"]
    send.assert_not_called()


def test_generic_probe_cannot_use_account_or_disabled_provider(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("plan", api_type="chatgpt_plan")
    mgr.add_provider("normal", provider_enabled=False)
    send = AsyncMock()
    monkeypatch.setattr("agent.llm.llm_client.LLMClient.probe_capabilities", send)
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        for binding in ({"api_type": "chatgpt_plan"}, {"provider_id": "plan"}, {"provider_id": "normal"}):
            payload = {"model": "demo", "base_url": "https://example.invalid", **binding}
            assert http.post("/models/probe", json=payload).json().get("error")
    send.assert_not_called()


def test_importing_a_connection_never_enables_fresh_local_login(app, monkeypatch):
    mgr = models._svc._manager()
    mgr.add_provider("plan", api_type="chatgpt_plan", account_enabled=True)
    fresh = models._svc.account("plan")
    assert not fresh.status()["signed_in"] and mgr.get_provider("plan").active
    monkeypatch.setattr(ChatGPT, "login", AsyncMock())
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        assert http.post(ACCOUNT + "/login").is_success
        assert not mgr.get_provider("plan").active
        assert not LLMManager(mgr.config_path).get_provider("plan").active
        assert http.post(ACCOUNT + "/enable").status_code == 400


def test_moving_gateway_cannot_rebind_unset_credentials_or_private_headers(app, monkeypatch):
    mgr = models._svc._manager()
    monkeypatch.delenv("AN_TEST_UNUSED_ACCOUNT_KEY", raising=False)
    mgr.add_provider("gateway", base_url="https://before.invalid/v1", api_key="${AN_TEST_UNUSED_ACCOUNT_KEY}")
    mgr.add_model("gateway", "chat", "chat")
    assert not mgr.get_provider("gateway").api_key
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        url = ROOT + "/gateway"
        move = {"base_url": "https://after.invalid/v1"}
        assert http.put(url, json=move).status_code == 400
        assert mgr.update_model("chat", extra_headers={"X-Gateway-Token": "fixture-only"})
        assert http.put(url, json={**move, "clear_api_key": True}).status_code == 400
        assert http.put(url, json={"base_url": "https://before.invalid/v2"}).is_success
        assert mgr.update_model("chat", extra_headers={})
        assert http.put(url, json={**move, "clear_api_key": True}).is_success
    monkeypatch.setenv("AN_TEST_UNUSED_ACCOUNT_KEY", "must-not-follow")
    restored = LLMManager(mgr.config_path).get_client("chat").config
    assert not restored.api_key and not restored.extra_headers and restored.base_url == move["base_url"]


def test_catalog_suggests_unique_ids_across_gateways_and_detects_local_aliases(app, monkeypatch):
    from agent.llm.provider_control import ProviderControl

    mgr = models._svc._manager()
    mgr.add_provider("one", base_url="https://one.invalid/v1")
    mgr.add_provider("two", base_url="https://two.invalid/v1")
    mgr.add_model("one", "same", "remote/same")
    mgr.add_model("two", "custom", "vendor/demo")
    catalog = [{"id": name} for name in ("remote/same", "a/shared", "b/shared", "vendor/demo")]
    monkeypatch.setattr(ProviderControl, "fetch_remote_models", AsyncMock(return_value=catalog))
    with TestClient(app, base_url=LOCAL, client=("127.0.0.1", 1234)) as http:
        items = http.get(ROOT + "/two/remote-models").json()["models"]
        assert [item["suggested_id"] for item in items] == ["two/remote/same", "shared", "two/b/shared", "custom"]
        assert [item["already_added"] for item in items] == [False, False, False, True]
        assert mgr.rename_model("custom", "renamed")
        item = http.get(ROOT + "/two/remote-models").json()["models"][-1]
        assert item["suggested_id"] == "renamed" and item["already_added"]
        assert all(set(item) == {"id"} for item in catalog)
