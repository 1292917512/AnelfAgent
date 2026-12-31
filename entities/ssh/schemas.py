"""SSH 实体的 Web API 数据模型。

所有出站模型一律不含凭据，仅暴露连接元信息与实时状态。
入站凭据更新时缺省或 null 表示保留，空字符串表示清空。
"""

from __future__ import annotations

from typing import List, Optional

from pydantic import BaseModel, Field

from core.network import ProxyMode


class ConnectionOut(BaseModel):
    """连接状态快照（出站，不含凭据）。"""

    name: str
    host: str = ""
    port: int = 22
    username: str = ""
    description: str = ""
    status: str = "disconnected"
    auto_connect: bool = False
    proxy_mode: ProxyMode = "direct"
    last_error: str = ""
    connected_at: int = 0
    last_used_at: int = 0
    is_default: bool = False
    has_password: bool = False
    has_key: bool = False


class ConnectionListResult(BaseModel):
    """连接列表（含默认连接名）。"""

    default: str = ""
    connections: List[ConnectionOut] = Field(default_factory=list)


class ConnectionCreateRequest(BaseModel):
    """新增连接请求。"""

    name: str = Field(..., min_length=1, max_length=32)
    host: str = Field(..., min_length=1)
    port: int = Field(22, ge=1, le=65535)
    username: str = Field(..., min_length=1)
    password: str = Field("", repr=False)
    key_path: str = Field("", repr=False)
    private_key: str = Field("", repr=False)
    passphrase: str = Field("", repr=False)
    description: str = ""


class ConnectionUpdateRequest(BaseModel):
    """更新连接请求，提交新私钥时替换另一来源的旧私钥。"""

    name: Optional[str] = Field(None, min_length=1, max_length=32)
    host: Optional[str] = None
    port: Optional[int] = Field(None, ge=1, le=65535)
    username: Optional[str] = None
    password: Optional[str] = Field(None, repr=False)
    key_path: Optional[str] = Field(None, repr=False)
    private_key: Optional[str] = Field(None, repr=False)
    passphrase: Optional[str] = Field(None, repr=False)
    description: Optional[str] = None


class ExecRequest(BaseModel):
    """Web 端执行命令请求。"""

    command: str = Field(..., min_length=1)
    timeout: int = Field(60, ge=1, le=600)
    work_dir: str = ""
    raw: bool = False
    proxy_mode: ProxyMode | None = None


class ExecResult(BaseModel):
    """命令执行结果。"""

    ok: bool = False
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    connection: str = ""
    truncated: bool = False
    work_dir: str = ""
    requested_work_dir: str = ""
    work_dir_tracking: bool = False
    login_user: str = ""
    host: str = ""
    proxy_mode: ProxyMode = "direct"
    elapsed_ms: int = 0
    error: str | None = None
    hint: str | None = None


class TransferResult(BaseModel):
    """文件传输结果。"""

    ok: bool = False
    connection: str = ""
    remote_path: str = ""
    local_path: str = ""
    size: int = 0


class SetDefaultRequest(BaseModel):
    """设置默认连接请求。"""

    name: str = Field(..., min_length=1)
