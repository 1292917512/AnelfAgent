"""视觉能力路由 — 图片/视频理解、图像生成/编辑、视频生成的提供者分发。

能力集合：
- understand：图片/视频内容理解（视觉模型链；视频仅投送声明 supports_video 的模型）
- image_gen：文生图 / 参考图生图
- image_edit：按文字指令编辑图片
- video：文/图生视频与任务管理（generate/query/list/cancel）

内部模型利用：内置 ``models`` 提供者桥接模型配置（llm_clients.json）中
vision/image_gen/image_edit/video 类型的模型优先级链；第三方组件经
agent.channel 或 entities._sdk 的 register_visual_provider 挂入同一路由。

模型可见：辅助识别回执包含实际模型与降级前的错误。
Token：只有降级时增加逐次诊断；缓存：仅影响动态工具结果。
"""

from __future__ import annotations

import asyncio
from typing import Any

from agent.capabilities import CapabilityNotSupported, CapabilityRouter, ProviderPolicy, ProviderUnavailable
from agent.llm.config import ModelType
from agent.llm.model_api import ImageContent, ModelResult
from agent.model_provider import ModelsProvider, media_receipt
from core.config import ConfigManager

CAP_UNDERSTAND = "understand"
CAP_IMAGE_GEN = "image_gen"
CAP_IMAGE_EDIT = "image_edit"
CAP_VIDEO = "video"

_CAPABILITY_MODEL_TYPE = {
    CAP_UNDERSTAND: ModelType.VISION,
    CAP_IMAGE_GEN: ModelType.IMAGE_GEN,
    CAP_IMAGE_EDIT: ModelType.IMAGE_EDIT,
    CAP_VIDEO: ModelType.VIDEO,
}

VISUAL_CAPABILITIES = tuple(_CAPABILITY_MODEL_TYPE)


def _recognition_result(result: ModelResult[str]) -> dict[str, Any]:
    """识别工具保留 model = 本地配置 ID 的已有约定。"""
    return {**result.details, "model": result.model_id, "model_id": result.model_id,
            "upstream_model": result.model, "description": result.value}


class ModelsVisualProvider(ModelsProvider):
    """将图片与视频操作映射到统一模型接口。"""

    model_types = _CAPABILITY_MODEL_TYPE

    def status_details(self, capability: str) -> dict[str, Any]:
        detail = super().status_details(capability)
        if capability == CAP_UNDERSTAND:
            detail["video_models"] = self.models.list_video_understanding_models()
        return detail

    async def _invoke(self, capability: str, **kwargs: Any) -> dict[str, Any]:
        if capability == CAP_UNDERSTAND:
            return await self._run_understand(**kwargs)
        if capability == CAP_IMAGE_GEN:
            reference = kwargs.get("reference_image")
            generated = await self.models.generate_image(
                kwargs["prompt"], image_size=kwargs["image_size"], n=kwargs["n"],
                num_inference_steps=kwargs["num_inference_steps"], options=kwargs.get("options"),
                reference_images=([reference] if reference else []) + list(kwargs.get("reference_images") or ()),
            )
            return media_receipt(generated, image_results=generated.value)
        if capability == CAP_IMAGE_EDIT:
            edited = await self.models.edit_image(
                kwargs["prompt"], image_path=kwargs.get("image_path", ""), image_paths=kwargs.get("image_paths"),
                image_size=kwargs.get("image_size", ""), n=kwargs.get("n", 1),
                num_inference_steps=kwargs["num_inference_steps"], options=kwargs.get("options"),
            )
            return media_receipt(edited, image_results=edited.value)
        if kwargs["op"] == "generate":
            video = await self.models.generate_video(
                kwargs["prompt"], first_frame_image=kwargs.get("first_frame_image", ""),
                last_frame_image=kwargs.get("last_frame_image", ""),
                subject_reference=kwargs.get("subject_reference", []),
                duration=kwargs.get("duration") or None, resolution=kwargs.get("resolution", ""),
                ratio=kwargs.get("ratio", ""),
            )
            return media_receipt(video, video_url=video.value)
        model_id = kwargs.get("model_id", "")
        if kwargs["op"] == "query":
            task = await self.models.query_video_task(kwargs["task_id"], model_id=model_id)
        elif kwargs["op"] == "list":
            task = await self.models.list_video_tasks(
                model_id=model_id, page_num=kwargs.get("page_num", 1),
                page_size=kwargs.get("page_size", 20), status=kwargs.get("status", ""),
            )
        elif kwargs["op"] == "cancel":
            task = await self.models.cancel_video_task(kwargs["task_id"], model_id=model_id)
        else:
            raise CapabilityNotSupported(f"未知视频操作: {kwargs['op']}")
        return media_receipt(task, **task.value)

    async def _run_understand(self, image_path: str, prompt: str, *, is_video: bool = False) -> dict[str, Any]:
        from agent.llm.image_utils import is_video_path

        if is_video or is_video_path(image_path):
            return await self._run_video_understand(image_path, prompt)
        image = ImageContent.from_source(image_path)
        return _recognition_result(await self.models.describe_images([image], prompt=prompt))

    async def _run_video_understand(self, video_path: str, prompt: str) -> dict[str, Any]:
        """在读取或下载视频之前确认有对应候选。"""
        from agent.llm.image_utils import download_video_to_base64, load_video_from_path

        if not self.models.list_video_understanding_models():
            raise ProviderUnavailable("未配置支持视频理解的模型，请在模型配置中开启 supports_video")
        if video_path.startswith(("http://", "https://")):
            video = await download_video_to_base64(video_path)
            if not video:
                raise RuntimeError("无法下载视频，请检查链接及网络")
        else:
            video = await asyncio.to_thread(load_video_from_path, video_path)
        return _recognition_result(await self.models.describe_video(video, prompt=prompt))

# ------------------------------------------------------------------
# 路由单例与配置
# ------------------------------------------------------------------

_router: CapabilityRouter | None = None


def _recognition_policy(capability: str, provider: str) -> ProviderPolicy:
    """读取识别提供者的总时限与失败处理；链顺序由已有优先级配置决定。"""
    if capability != CAP_UNDERSTAND:
        return ProviderPolicy()
    policies = ConfigManager.get("vision_understand_provider_policy", {})
    if not isinstance(policies, dict):
        raise ValueError("vision_understand_provider_policy 必须是按提供者名称索引的 JSON 对象")
    return ProviderPolicy.model_validate(policies.get(provider, {}))


def get_visual_router() -> CapabilityRouter:
    """视觉能力路由器单例（内部 models 提供者随首次获取注册）。"""
    global _router
    if _router is None:
        _router = ModelsVisualProvider().router(
            config_key="vision_provider_priority", log_tag="视觉", provider_policy=_recognition_policy,
        )
    return _router


def reset_visual_router() -> None:
    """重置路由器（测试用）。"""
    global _router
    _router = None


def get_default_param(key: str, fallback: Any = "") -> Any:
    """读取视觉默认参数（image_size / video_resolution / video_duration）。"""
    return ConfigManager.get(f"vision_default_{key}", fallback)


def apply_style(prompt: str, style: str) -> str:
    """将风格预设拼接到提示词末尾；未命中预设时按原始风格描述拼接。"""
    if not style.strip():
        return prompt
    presets = ConfigManager.get("vision_style_presets", {}) or {}
    suffix = presets.get(style.strip(), style.strip()) if isinstance(presets, dict) else style.strip()
    return f"{prompt}, {suffix}"
