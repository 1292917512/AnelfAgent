"""能力路由框架（agent.capabilities）单元测试：优先级链、跳过、降级、错误聚合、错误归因。"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest

from agent.capabilities import (
    CapabilityNotSupported,
    CapabilityRouter,
    ProviderChainError,
    ProviderUnavailable,
    classify_provider_errors,
)
from core.tool_errors import ErrorCause


class _FakeProvider:
    """可编排行为的假提供者。"""

    def __init__(
        self,
        name: str,
        caps: frozenset,
        configured: bool = True,
        result: Dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.capabilities = caps
        self._configured = configured
        self._result = result or {"data": "ok"}
        self._error = error
        self.calls: list = []

    def is_configured(self, capability: str) -> bool:
        return self._configured

    def status_details(self, capability: str) -> Dict[str, Any]:
        return {}

    async def run(self, capability: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append((capability, kwargs))
        if self._error:
            raise self._error
        return dict(self._result)


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch):
    """隔离配置的路由器（链配置键返回 None → 默认链 + 组件自动入链）。"""
    from core.config import ConfigManager
    monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda k, d=None: None))
    return CapabilityRouter(config_key="test_priority", default_chain=["models"], log_tag="测试",
                            allow_fallback=lambda _: True)


class TestChainSemantics:
    @pytest.mark.parametrize(("domain", "cap"), [("visual", "understand"), ("sound", "tts")])
    def test_extension_owns_a_shared_implementation_and_cannot_remove_another(
        self, domain, cap, monkeypatch,
    ):
        from types import ModuleType

        from agent.audio import capabilities as audio
        from agent.media_api import unregister_media_components
        from agent.vision import capabilities as vision

        monkeypatch.setattr(audio, "_router", None)
        monkeypatch.setattr(vision, "_router", None)
        router = vision.get_visual_router() if domain == "visual" else audio.get_sound_router()
        models = router.get("models")
        provider = _FakeProvider("reader", frozenset({cap}))
        adapter = ModuleType("channels.fixture.adapter")
        other = ModuleType("entities.fixture.provider")
        for module, sdk in [(adapter, "agent.channel"), (other, "entities._sdk")]:
            exec(f"from {sdk} import register_{domain}_provider as register, "
                 f"unregister_{domain}_provider as unregister", module.__dict__)
            module.provider = provider
        exec("register(provider)", adapter.__dict__)
        assert router.get("reader") is provider
        with pytest.raises(ValueError, match="已占用"):
            exec("register(provider)", other.__dict__)
        other.reserved = _FakeProvider("models", frozenset({cap}))
        with pytest.raises(ValueError, match="已占用"):
            exec("register(reserved)", other.__dict__)
        exec("unregister('reader'); unregister('models')", other.__dict__)
        unregister_media_components("entities.fixture")
        assert router.get("reader") is provider and router.get("models") is models
        unregister_media_components("channels.fixture")
        assert not router.get("reader") and router.get("models") is models

    @pytest.mark.parametrize(("domain", "cap", "other"), [
        ("vision", "understand", "image_edit"), ("sound", "tts", "music"),
    ])
    async def test_settings_share_validation_and_do_not_rewrite_other_chains(
        self, domain, cap, other, monkeypatch,
    ):
        from agent.audio import capabilities as audio
        from agent.audio.gen_tools import sound_config
        from agent.vision import capabilities as vision
        from agent.vision.gen_tools import vision_config
        from core.config import ConfigManager, ConfigRegistry

        monkeypatch.setattr(audio, "_router", None)
        monkeypatch.setattr(vision, "_router", None)
        configure = vision_config if domain == "vision" else sound_config
        router = vision.get_visual_router() if domain == "vision" else audio.get_sound_router()
        router.register(_FakeProvider("local", frozenset({cap})))
        router.register(_FakeProvider("other", frozenset({other})))
        key = f"provider_priority.{cap}"
        config = ConfigRegistry.get_item(router.config_key)
        stored = {other: ["offline"]}
        ConfigManager.set(router.config_key, stored)
        for bad in ["null", "1", "{}", '["auto"]', '[" "]', "[1]", '["missing"]', '["other"]']:
            assert json.loads(await configure("set", key, bad))["cause"] == "param"
        assert ConfigManager.get(router.config_key) == stored
        for bad_chain in [None, 1, {}, ["auto"], [""], [1]]:
            with pytest.raises(ValueError):
                config.coerce_value({cap: bad_chain})
        normalized = {cap: ["local", "models"], **stored}
        assert config.coerce_value({cap: [" local ", "local", "models"], **stored}) == normalized
        result = json.loads(await configure("set", key, " local,local,models "))
        assert result["chain"] == ["local", "models"]
        assert json.loads(await configure("get"))["config"]["provider_priority"] == normalized
        assert json.loads(await configure("set", key, "[]"))["chain"] == router.default_chain(cap)
        assert ConfigManager.get(router.config_key) == stored
        monkeypatch.setattr(ConfigManager, "environment_override", staticmethod(lambda _: "ANELF_MANAGED"))
        assert json.loads(await configure("set", key, "models"))["cause"] == "config"
        assert ConfigManager.get(router.config_key) == stored

    async def test_malformed_override_does_not_enable_auto_dispatch(self, router, monkeypatch):
        from core.config import ConfigManager

        monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda *_: {"tts": ["models", None]}))
        impl = _FakeProvider("models", frozenset({"tts", "music"}))
        router.register(impl)
        status = router.status(["tts", "music"])
        assert status["chains"] == {"tts": [], "music": ["models"]}
        assert status["config_errors"]["tts"] == router.availability("tts")["config_error"]
        assert (await router.run("tts", "合成"))["cause"] == "config"
        assert not impl.calls
        assert (await router.run("tts", "合成", provider="models"))["success"]

    def test_component_auto_joins_default_chain(self, router):
        """未显式配置链时，已注册组件自动追加到默认链尾（即插即用）。"""
        router.register(_FakeProvider("models", frozenset({"tts"})))
        router.register(_FakeProvider("minimax", frozenset({"tts"})))
        assert router.chain("tts") == ["models", "minimax"]

    def test_configured_chain_respected_exactly(self, router, monkeypatch: pytest.MonkeyPatch):
        """显式配置非空链时严格按配置（可用于排除组件）。"""
        from core.config import ConfigManager
        monkeypatch.setattr(
            ConfigManager, "get",
            staticmethod(lambda k, d=None: {"tts": ["minimax"]}),
        )
        router.register(_FakeProvider("models", frozenset({"tts"})))
        router.register(_FakeProvider("minimax", frozenset({"tts"})))
        assert router.chain("tts") == ["minimax"]

    def test_register_requires_name_and_capabilities(self, router):
        with pytest.raises(ValueError):
            router.register(_FakeProvider("", frozenset({"tts"})))
        with pytest.raises(ValueError):
            router.register(_FakeProvider("x", frozenset()))


class TestChainRouting:
    @pytest.mark.parametrize(("capability", "kind"), [
        ("image_gen", "image_gen"), ("video", "video"), ("understand", "vision"),
        ("tts", "tts"), ("voice_mgmt", "tts"), ("music", "music"),
    ])
    async def test_media_router_uses_model_type_policy(
        self, capability: str, kind: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent.audio import capabilities as sound
        from agent.vision import capabilities as visual
        from core.config import ConfigManager

        if capability in visual.VISUAL_CAPABILITIES:
            monkeypatch.setattr(visual, "_router", None)
            router = visual.get_visual_router()
        else:
            monkeypatch.setattr(sound, "_router", None)
            router = sound.get_sound_router()
        ConfigManager.set(f"model_fallback_{kind}", False)
        caps = frozenset({capability})
        # 内置模型链抛异常，组件也可返回含诊断的失败结果。
        primary = _FakeProvider("models", caps, error=ProviderChainError("offline", {"primary": "HTTP 503"}))
        component = _FakeProvider("component", caps)
        router.register(primary)
        router.register(component)
        result = await router.run(capability, "test")
        assert result["success"] is False and result["errors"]["primary"] == "HTTP 503"
        assert component.calls == []
        router.register(_FakeProvider("models", caps, result={"error": "timeout", "trace_id": "req-1"}))
        result = await router.run(capability, "test")
        assert result["success"] is False and result["trace_id"] == "req-1"
        assert component.calls == []
        ConfigManager.set(f"model_fallback_{kind}", True)
        result = await router.run(capability, "test")
        assert result["provider"] == "component" and result["fallback_from"] == ["models"]
        router.register(primary)
        result = await router.run(capability, "test")
        assert result["fallback_from"] == ["models"]
        assert result["provider_model_errors"] == {"models": {"primary": "HTTP 503"}}

    @pytest.mark.parametrize("fallback", [True, False])
    async def test_vision_timeout_uses_provider_policy_and_reports_actual_route(self, monkeypatch, fallback):
        import asyncio

        from agent.vision import capabilities as visual
        from core.config import ConfigManager

        monkeypatch.setattr(visual, "_router", None)
        router = visual.get_visual_router()
        slow = _FakeProvider("slow", frozenset({"understand"}))
        backup = _FakeProvider("backup", slow.capabilities, result={"model": "ocr-v2", "description": "文字"})
        stopped = asyncio.Event()

        async def delayed(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(slow, "run", delayed)
        router.register(slow)
        router.register(backup)
        ConfigManager.set("vision_provider_priority", {"understand": ["slow", "backup"]})
        ConfigManager.set("vision_understand_provider_policy", {"slow": {"timeout": 0.02, "fallback": fallback}})
        result = await router.run("understand", "识图")
        assert stopped.is_set() and result["success"] is fallback
        if fallback:
            assert result["provider"] == "backup" and result["model"] == "ocr-v2"
            assert result["fallback_from"] == ["slow"] and "TimeoutError" in result["primary_error"]
        else:
            assert result["cause"] == "timeout" and not backup.calls

    async def test_failure_payload_falls_back_without_claiming_success(self, router):
        router.register(_FakeProvider("models", frozenset({"tts"}), result={"error": "HTTP 503"}))
        router.register(_FakeProvider("minimax", frozenset({"tts"}), result={"audio": "ok"}))
        result = await router.run("tts", "语音合成")
        assert result["success"] is True
        assert result["provider"] == "minimax"
        assert result["fallback_from"] == ["models"]

    @pytest.mark.parametrize("explicit,unknown", [(True, False), (False, True)])
    async def test_explicit_failure_or_unknown_outcome_does_not_replay(self, router, explicit, unknown):
        payload = {"success": False, "error": "job status unavailable", "job_id": "job-1"}
        if unknown:
            payload["outcome"] = "unknown"
        router.register(_FakeProvider("models", frozenset({"video"}), result=payload))
        fallback = _FakeProvider("minimax", frozenset({"video"}))
        router.register(fallback)
        result = await router.run("video", "生成", provider="models" if explicit else "auto")
        assert result["success"] is False
        assert result["job_id"] == "job-1"
        assert result["capability"] == "video"
        assert fallback.calls == []

    async def test_primary_success(self, router):
        models = _FakeProvider("models", frozenset({"tts"}), result={"audio": 1})
        minimax = _FakeProvider("minimax", frozenset({"tts"}))
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", text="hi")
        assert out["success"] is True
        assert out["provider"] == "models"
        assert "fallback_from" not in out
        assert minimax.calls == []

    async def test_fallback_on_failure(self, router):
        models = _FakeProvider("models", frozenset({"tts"}), error=RuntimeError("HTTP 500 boom"))
        minimax = _FakeProvider("minimax", frozenset({"tts"}), result={"audio": 2})
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", text="hi")
        assert out["success"] is True
        assert out["provider"] == "minimax"
        assert out["fallback_from"] == ["models"]
        assert "HTTP 500" in out["primary_error"]

    async def test_skip_unconfigured(self, router):
        models = _FakeProvider("models", frozenset({"tts"}), configured=False)
        minimax = _FakeProvider("minimax", frozenset({"tts"}), result={"audio": 3})
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", text="hi")
        assert out["success"] is True
        assert out["provider"] == "minimax"
        assert models.calls == []
        assert "fallback_from" not in out  # 跳过不算失败

    async def test_capability_not_supported_falls_through(self, router):
        models = _FakeProvider("models", frozenset({"tts"}), error=CapabilityNotSupported("不支持"))
        minimax = _FakeProvider("minimax", frozenset({"tts"}), result={"audio": 4})
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", text="hi")
        assert out["provider"] == "minimax"

    async def test_not_implemented_falls_through(self, router):
        models = _FakeProvider("models", frozenset({"voice_mgmt"}), error=NotImplementedError("协议不支持"))
        minimax = _FakeProvider("minimax", frozenset({"voice_mgmt"}), result={"voice_id": "v1"})
        router.register(models)
        router.register(minimax)
        out = await router.run("voice_mgmt", "音色查询", op="list")
        assert out["provider"] == "minimax"

    async def test_provider_not_in_chain_capability(self, router):
        """链上提供者未声明该能力时跳过。"""
        models = _FakeProvider("models", frozenset({"asr"}))  # 不含 tts
        minimax = _FakeProvider("minimax", frozenset({"tts"}), result={"audio": 5})
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", text="hi")
        assert out["provider"] == "minimax"
        assert models.calls == []


class TestProviderOverride:
    async def test_explicit_provider(self, router):
        models = _FakeProvider("models", frozenset({"tts"}), error=AssertionError("不应被调用"))
        minimax = _FakeProvider("minimax", frozenset({"tts"}), result={"audio": 6})
        router.register(models)
        router.register(minimax)
        out = await router.run("tts", "语音合成", provider="minimax", text="hi")
        assert out["provider"] == "minimax"
        assert models.calls == []

    async def test_unknown_provider(self, router):
        out = await router.run("tts", "语音合成", provider="nope", text="hi")
        assert "error" in out
        assert out.get("cause") == "param"

    async def test_explicit_provider_not_supporting_capability(self, router):
        """显式指定不支持该能力的提供者 → PARAM 错误并告知谁支持。"""
        router.register(_FakeProvider("models", frozenset({"music"})))
        router.register(_FakeProvider("minimax", frozenset({"tts"})))
        out = await router.run("music", "音乐生成", provider="minimax", op="generate")
        assert "error" in out
        assert out.get("cause") == "param"
        assert out.get("retryable") is False
        assert "models" in out.get("hint", "")
        assert "auto" in out.get("hint", "")


class TestErrorAggregation:
    async def test_all_fail(self, router):
        router.register(_FakeProvider("models", frozenset({"tts"}), error=RuntimeError("HTTP 401 unauthorized")))
        router.register(_FakeProvider("minimax", frozenset({"tts"}), error=RuntimeError("timeout")))
        out = await router.run("tts", "语音合成", text="hi")
        assert "error" in out
        assert out.get("cause") == "config"  # 401 归因优先
        assert "models" in out["errors"] and "minimax" in out["errors"]

    async def test_all_skipped(self, router):
        router.register(_FakeProvider("models", frozenset({"tts"}), configured=False))
        router.register(_FakeProvider("minimax", frozenset({"tts"}), configured=False))
        out = await router.run("tts", "语音合成", text="hi")
        assert "error" in out
        assert out.get("cause") == "config"
        assert out.get("retryable") is False
        assert "skipped" in out

    async def test_model_errors_merged(self, router):
        exc = ProviderChainError("所有 tts 模型均调用失败", {"minimax-tts": "HTTP 429 限流"})
        router.register(_FakeProvider("models", frozenset({"tts"}), error=exc))
        router.register(_FakeProvider("minimax", frozenset({"tts"}), error=ProviderUnavailable("未配置")))
        out = await router.run("tts", "语音合成", text="hi")
        assert "minimax-tts" in out["errors"]
        assert out.get("cause") == "network"  # 429 → 限流可重试
        assert out.get("retryable") is True


class TestStatus:
    def test_automatic_chains_remain_distinct_from_overrides(self, router, monkeypatch):
        from core.config import ConfigManager
        monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda k, d=None: {"tts": ["minimax", "minimax"]}))
        router.register(_FakeProvider("models", frozenset({"tts", "music"})))
        router.register(_FakeProvider("minimax", frozenset({"tts"})))
        status = router.status(["tts", "music"])
        assert status["overrides"] == {"tts": ["minimax"]}
        assert status["defaults"]["tts"] == ["models", "minimax"]
        assert status["chains"]["tts"] == ["minimax"]

    def test_status_reports_providers_and_chains(self, router):
        router.register(_FakeProvider("models", frozenset({"tts", "music"}), configured=True))
        router.register(_FakeProvider("minimax", frozenset({"tts"}), configured=False))
        status = router.status(["tts", "music"])
        assert status["chains"]["tts"] == ["models", "minimax"]
        assert status["chains"]["music"] == ["models"]
        providers = {p["name"]: p for p in status["providers"]}
        assert providers["models"]["configured"] == {"music": True, "tts": True}
        assert providers["minimax"]["configured"] == {"tts": False}


class TestClassifyProviderErrors:
    def test_auth(self) -> None:
        cause, retryable, hint = classify_provider_errors(
            {"m1": "HTTP 401: missing api secret key (1004)"}
        )
        assert cause == ErrorCause.CONFIG
        assert not retryable
        assert "密钥" in hint

    def test_balance(self) -> None:
        cause, retryable, hint = classify_provider_errors(
            {"m1": "MiniMax API 错误 (1008): 余额不足"}
        )
        assert cause == ErrorCause.CONFIG
        assert not retryable
        assert "余额" in hint

    def test_sensitive_content(self) -> None:
        cause, retryable, hint = classify_provider_errors(
            {"m1": "HTTP 422: sensitive content (1026)"}
        )
        assert cause == ErrorCause.PARAM
        assert not retryable
        assert "敏感" in hint

    def test_timeout(self) -> None:
        cause, retryable, _ = classify_provider_errors(
            {"m1": "视频生成超时（600s 内未完成）"}
        )
        assert cause == ErrorCause.TIMEOUT
        assert retryable

    def test_default_network(self) -> None:
        cause, retryable, hint = classify_provider_errors(
            {"m1": "HTTP 500: internal error (1000)"}
        )
        assert cause == ErrorCause.NETWORK
        assert retryable
        assert hint

    def test_expired_link(self) -> None:
        cause, retryable, hint = classify_provider_errors({
            "models": "无法下载图片（链接可能已过期）: https://cdn.example.com/img?token=...",
            "minimax": "图片下载失败（HTTP 400），链接已过期或失效",
        })
        assert cause == ErrorCause.NOT_FOUND
        assert not retryable
        assert "过期" in hint
