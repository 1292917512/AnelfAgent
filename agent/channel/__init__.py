"""频道系统 — BaseChannel。

每个平台适配器作为"频道"注册，自动将能力声明为 EntityRegistry 工具，
AI 通过两级发现机制按需使用频道功能。
"""

from agent.execution_control import request_execution_stop
from agent.llm.adapter_base import MediaOutcomeUnknown
from agent.llm.model_api import (
    ChatResult,
    ChoiceQuestion,
    ImageContent,
    JsonValue,
    JudgmentError,
    JudgmentReport,
    LLMNotConfiguredError,
    ModelAPI,
    ModelCallError,
    ModelResult,
    ModelType,
    MusicResult,
    NoulCriteria,
    NoulQuestion,
    Question,
    ScoreQuestion,
    VideoContent,
    get_model_api,
)
from agent.media_api import (
    CapabilityNotSupported,
    CapabilityProvider,
    CapturedFrame,
    FrameReader,
    ProviderUnavailable,
    VisionReceipt,
    VisionStream,
    VisualSource,
    frame_cells,
    open_vision_stream,
    push_external_frame,
    register_sound_provider,
    register_vision_source,
    register_visual_provider,
    unregister_sound_provider,
    unregister_vision_source,
    unregister_visual_provider,
    vision_ingest_frame,
    vision_look,
)
from core.cancellation import ExecutionSignal, ToolCancelled, get_execution_signal
from core.network import (
    AsyncNetworkTransport,
    NetworkProbeRequest,
    NetworkRoute,
    NetworkTransport,
    ProxyMode,
    async_network_client,
    diagnose_network,
    get_proxy_status,
    get_proxy_url,
    network_client,
    open_proxy_socket,
    resolve_network_route,
    resolve_socket_route,
)
from core.provider_keys import (
    CredentialField,
    get_provider_key,
    list_provider_keys,
    register_provider_key,
    set_provider_fields,
    set_provider_key,
)

from .base import BaseChannel, ChannelConfig, ChannelMetadata
from .manager import ChannelManager, get_channel_manager
from .pipeline import InputPipeline
from .schemas import (
    AdapterChannel,
    AdapterMessage,
    AdapterSendRequest,
    AdapterUser,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    ChannelUserRole,
    CommandResponse,
    CommandResponseStatus,
    HealthStatus,
    MessageSegment,
    SegmentType,
    SendRequest,
    SendResponse,
    SendSegment,
)
from .tool_bridge import channel_tool

__all__ = [
    "request_execution_stop", "get_execution_signal", "ExecutionSignal", "ToolCancelled",
    "CredentialField", "register_provider_key", "get_provider_key", "list_provider_keys",
    "set_provider_key", "set_provider_fields",
    "open_vision_stream", "push_external_frame", "FrameReader", "VisionStream", "VisionReceipt",
    "register_vision_source", "unregister_vision_source", "vision_ingest_frame", "vision_look",
    "VisualSource", "CapturedFrame", "frame_cells",
    "register_visual_provider", "unregister_visual_provider",
    "register_sound_provider", "unregister_sound_provider",
    "CapabilityProvider", "ProviderUnavailable", "CapabilityNotSupported",
    "get_model_api", "ModelAPI", "ModelType", "ModelResult", "ModelCallError", "LLMNotConfiguredError", "MediaOutcomeUnknown",
    "ChatResult", "ImageContent", "VideoContent", "MusicResult",
    "ChoiceQuestion", "NoulQuestion", "NoulCriteria", "ScoreQuestion", "Question",
    "JsonValue", "JudgmentReport", "JudgmentError",
    "NetworkProbeRequest", "diagnose_network", "get_proxy_status",
    "AsyncNetworkTransport", "NetworkTransport", "NetworkRoute", "ProxyMode",
    "async_network_client", "network_client", "get_proxy_url", "resolve_network_route",
    "open_proxy_socket", "resolve_socket_route",
    "AdapterChannel",
    "AdapterMessage",
    "AdapterSendRequest",
    "AdapterUser",
    "BaseChannel",
    "ChannelConfig",
    "ChannelInfo",
    "ChannelManager",
    "ChannelMetadata",
    "ChannelType",
    "ChannelUser",
    "ChannelUserRole",
    "CommandResponse",
    "CommandResponseStatus",
    "HealthStatus",
    "InputPipeline",
    "MessageSegment",
    "SegmentType",
    "SendRequest",
    "SendResponse",
    "SendSegment",
    "channel_tool",
    "get_channel_manager",
]
