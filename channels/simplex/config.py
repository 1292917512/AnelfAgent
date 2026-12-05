from pydantic import Field

from channels._shared.service_channel import NativeGroupConfig


class SimplexConfig(NativeGroupConfig):
    endpoint: str = Field(default="ws://127.0.0.1:5225", description="本机官方 simplex-chat -p 的 WebSocket 地址")
    profile_id: int = Field(default=1, ge=1, description="当前官方 CLI 数据库的 active userId")
    files_dir: str = Field(default="", description="允许读取的本机 CLI 接收附件目录，留空只接收附件说明")


CONFIG_MODEL = SimplexConfig
