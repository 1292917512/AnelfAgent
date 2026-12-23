"""视觉生成工具（agent.vision.gen_tools）单元测试：主模型直注与识别链回退。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, Dict

import pytest

import agent.vision.gen_tools as gen_tools
from agent.context.media import can_present_tool_image, tool_image_target
from agent.llm.config import LLMClientConfig
from agent.vision.gen_tools import recognize_image, recognize_video


async def test_recognition_provider_policy_round_trip_rejects_invalid_timeout():
    key = "understand_provider_policy.models"
    result = json.loads(await gen_tools.vision_config("set", key, '{"timeout":12,"fallback":false}'))
    assert result["success"] and result["value"] == {"timeout": 12, "fallback": False}
    assert json.loads(await gen_tools.vision_config("set", key, '{"timeout":-1}'))["cause"] == "param"
    config = json.loads(await gen_tools.vision_config("get"))["config"]
    assert config["understand_provider_policy"]["models"] == result["value"]
    assert json.loads(await gen_tools.vision_config("set", key, "{}"))["success"]
    assert not json.loads(await gen_tools.vision_config("get"))["config"]["understand_provider_policy"]


async def test_default_background_recognition_retains_scope_and_result(local_image, chain_spy):
    from agent.mind.background.tasks import BackgroundTaskRegistry
    from agent.mind.tools.ports import mind_port
    from core.conversation_scope import bind_scope, reset_scope

    registry = BackgroundTaskRegistry()
    mind_port.set(SimpleNamespace(background_tasks=registry))
    token = bind_scope("user_webui:1#image")
    try:
        result = json.loads(await recognize_image(local_image, prompt="读错误文字"))
        assert result["background"] and result["status"] == "running"
        assert not chain_spy["called"]
        await asyncio.sleep(0)
        assert not registry.running("user_webui:1#image")
        completed = await registry.wait_any("user_webui:1#image", 0, task_id=result["task_id"])
        assert completed.completions[0].success
        assert json.loads(completed.completions[0].summary)["description"] == "一只猫"
        assert registry.completed("user_qq:1") == []
    finally:
        reset_scope(token)
        mind_port.unbind()
        await registry.close()


@pytest.fixture
def local_image(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    """伪造 workspace 内存在的图片文件，沙箱解析直通。"""
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG-fake")
    monkeypatch.setattr(gen_tools.ws, "resolve_workspace_path", lambda p: str(img))
    return str(img)


@pytest.fixture
def local_video(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    """伪造 workspace 内存在的视频文件，沙箱解析直通。"""
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"fake")
    monkeypatch.setattr(gen_tools.ws, "resolve_workspace_path", lambda p: str(clip))
    return str(clip)


@pytest.fixture
def chain_spy(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """mock 视觉能力路由并记录调用情况。"""
    state: Dict[str, Any] = {"called": False}

    class _FakeRouter:
        def names(self) -> list:
            return ["models"]

        async def run(self, capability: str, label: str, **kwargs: Any) -> Dict[str, Any]:
            state["called"] = True
            state["capability"] = capability
            state["label"] = label
            state["kwargs"] = kwargs
            return {"success": True, "description": "一只猫", "model": "v1"}

    monkeypatch.setattr(gen_tools, "get_visual_router", lambda: _FakeRouter())
    return state


async def test_only_compatible_tool_result_receivers_get_the_original(local_image, chain_spy):
    remote = "https://example.com/a.png"
    with tool_image_target(LLMClientConfig(supports_vision=True, vision_format="url")):
        assert json.loads(await recognize_image(remote))["_multimodal"]
        assert not chain_spy["called"]
        for source in [local_image, "data:image/png;base64,aW1hZ2U="]:
            assert json.loads(await recognize_image(source, background=False))["description"] == "一只猫"
        with tool_image_target(LLMClientConfig(supports_vision=False)):
            assert not can_present_tool_image(remote)
        assert can_present_tool_image(remote)
    assert not can_present_tool_image(remote)


class TestDirectInjectFastPath:
    """主模型具备视觉能力：跳过识别链，直接按 _multimodal 约定回注原图。"""

    @pytest.fixture(autouse=True)
    def _vision_main_model(self) -> Iterator[None]:
        with tool_image_target(LLMClientConfig(supports_vision=True)):
            yield

    async def test_skips_chain_and_injects(
            self, local_image: str, chain_spy: Dict[str, Any],
    ) -> None:
        out = json.loads(await recognize_image(
            image_path="workspace/shot.png", prompt="评估渲染质量",
        ))

        assert chain_spy["called"] is False
        assert out["success"] is True
        assert out["_multimodal"] is True
        assert out["images"] == [local_image]
        assert out["image_path"] == local_image
        # 分析要求随注入文本自包含（模型轮内可见自己的调用参数，此为兜底）
        assert "评估渲染质量" in out["text"]

    @pytest.mark.parametrize("source", ["https://example.com/a.jpg", "data:image/png;base64,aW1hZ2U="])
    @pytest.mark.parametrize("background", [True, False])
    async def test_remote_and_inline_images_use_direct_injection(
            self, chain_spy: Dict[str, Any], source: str, background: bool,
    ) -> None:
        out = json.loads(await recognize_image(background=background, image_path=source))
        assert chain_spy["called"] is False
        assert out["_multimodal"] is True
        assert out["images"] == [source]
        assert "task_id" not in out

    async def test_video_still_uses_chain(
            self, local_video: str, chain_spy: Dict[str, Any],
    ) -> None:
        out = json.loads(await recognize_image(background=False, image_path="workspace/clip.mp4"))

        assert chain_spy["called"] is True
        assert "_multimodal" not in out

    @pytest.mark.parametrize("source", ["workspace/shot.png", "https://example.com/a.jpg", "data:image/png;base64,aW1hZ2U="])
    async def test_explicit_provider_forces_chain(
            self, local_image: str, chain_spy: Dict[str, Any], source: str,
    ) -> None:
        """显式指定 provider = 明确要求识别链，不走直注。"""
        out = json.loads(await recognize_image(
            image_path=source, provider="models", background=False,
        ))

        assert chain_spy["called"] is True
        assert "_multimodal" not in out
        assert out["description"] == "一只猫"


class TestVisionChainFallback:
    """主模型无视觉能力：走视觉模型链，返回文字描述。"""

    async def test_chain_description_returned(
            self, local_image: str, chain_spy: Dict[str, Any],
    ) -> None:
        out = json.loads(await recognize_image(background=False, image_path="workspace/shot.png"))

        assert chain_spy["called"] is True
        assert out["description"] == "一只猫"
        assert out["model"] == "v1"
        assert out["image_path"] == local_image
        assert "_multimodal" not in out

    async def test_chain_failure_not_injected(
            self, monkeypatch: pytest.MonkeyPatch, local_image: str,
    ) -> None:
        class _FailRouter:
            def names(self) -> list:
                return ["models"]

            async def run(self, capability: str, label: str, **kwargs: Any) -> Dict[str, Any]:
                return {"success": False, "error": "无可用视觉模型"}

        monkeypatch.setattr(gen_tools, "get_visual_router", lambda: _FailRouter())
        out = json.loads(await recognize_image(background=False, image_path="workspace/shot.png"))

        assert "_multimodal" not in out
        assert out["error"] == "无可用视觉模型"


class TestRecognizeVideo:
    """recognize_video 独立工具入口：视频始终走识别链，不直注主模型。"""

    async def test_video_without_filename_uses_video_route(self, chain_spy: Dict[str, Any]) -> None:
        url = "https://example.com/media?id=42"
        with tool_image_target(LLMClientConfig(supports_vision=True, vision_format="url")):
            out = json.loads(await recognize_video(background=False, video_path=url))
        assert chain_spy["kwargs"]["is_video"] and chain_spy["kwargs"]["image_path"] == url
        assert chain_spy["label"] == "视频识别" and "_multimodal" not in out

    async def test_video_uses_chain_even_with_vision_main_model(
            self, local_video: str, chain_spy: Dict[str, Any],
    ) -> None:
        """主模型有视觉也不直注（视频无法注入本地 block），走视频识别链。"""
        with tool_image_target(LLMClientConfig(supports_vision=True)):
            out = json.loads(await recognize_video(background=False, video_path="workspace/clip.mp4"))

        assert chain_spy["called"] is True
        assert chain_spy["capability"] == "understand"
        assert chain_spy["label"] == "视频识别"
        assert chain_spy["kwargs"]["image_path"] == local_video
        assert out["description"] == "一只猫"
        assert out["image_path"] == local_video
        assert "_multimodal" not in out

    async def test_default_prompt_is_video(
            self, local_video: str, chain_spy: Dict[str, Any],
    ) -> None:
        await recognize_video(background=False, video_path="workspace/clip.mp4")

        assert "视频" in chain_spy["kwargs"]["prompt"]

    async def test_missing_path_param_error(self) -> None:
        out = json.loads(await recognize_video())
        assert "error" in out
