from pydantic import Field

from channels._shared.service_channel import ServiceConfig


class A2AConfig(ServiceConfig):
    public_url: str = Field(
        default="",
        description="客户端可访问的 HTTPS 频道根地址，含 /api/channels/a2a。发现入口为其下的 /.well-known/agent-card.json，可在域名根路径映射到此入口",
    )
    client_tokens: str = Field(
        default="",
        repr=False,
        description="客户端名到独立长令牌的 JSON 对象",
        json_schema_extra={"value_type": "password"},
    )
    agent_name: str = "AnelfAgent"
    task_timeout: int = Field(default=300, ge=10, le=3600, description="接收任务等待本地回复的最长秒数")


CONFIG_MODEL = A2AConfig
