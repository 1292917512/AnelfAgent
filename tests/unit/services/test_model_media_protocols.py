"""模型配置页媒体协议清单测试。"""

from services.model import ModelService


def test_media_protocols_reflect_registered_capabilities() -> None:
    protocols = {item["value"]: set(item["capabilities"]) for item in ModelService.list_media_protocols()}

    assert {"asr", "tts", "image", "video"} <= protocols["dashscope"]
    assert {"tts", "video", "music"} <= protocols["minimax"]
    assert "image" in protocols["siliconflow"]


def test_catalog_follows_component_lifetime(monkeypatch) -> None:
    from agent.llm import image_adapters
    from agent.llm.adapter_base import AdapterRegistry

    registry = AdapterRegistry[image_adapters.ImageGenAdapter]("图片")
    monkeypatch.setattr(image_adapters, "_REGISTRY", registry)

    class AddedImages(image_adapters.OpenAIImagesAdapter):
        name = "custom-image-protocol"

    registry.register(AddedImages())
    assert {"value": AddedImages.name, "capabilities": ["image"]} in ModelService.list_media_protocols()
    registry.unregister_by_module(__name__)
    assert all(p["value"] != AddedImages.name for p in ModelService.list_media_protocols())
