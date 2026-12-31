"""Cognee 边界层的稳定类型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class CogneeIndexBusy(RuntimeError):
    """索引写入或恢复期间暂不接受读取；不代表索引损坏或检索无结果。"""


class CogneePipelineError(RuntimeError):
    """把流水线失败结果转换为异常，并保留根因类型供重试分类。"""

    def __init__(self, operation: str, error_class: str, message: str) -> None:
        self.error_class = error_class
        cause = error_class or "UnknownError"
        detail = message.removeprefix(f"{cause}: ")
        super().__init__(f"Cognee {operation} 失败: {cause}" + (f": {detail}" if detail else ""))


class ChatProbeResult(BaseModel):
    """抽取测试可公开的结果，不包含端点、凭据、输入或模型原文。"""

    model: str
    instructor_mode: str
    node_count: int = Field(ge=2)
    edge_count: int = Field(ge=1)
    elapsed_ms: int = Field(ge=0)


class CogneeAvailability(BaseModel):
    installed: bool
    enabled: bool
    ready: bool
    configuration_required: bool = False
    extraction_revision: int = Field(default=0, exclude=True)
    model_wait: float = Field(default=0, exclude=True)
    model_busy: bool = Field(default=False, exclude=True)
    model_recovering: bool = Field(default=False, exclude=True)
    version: str = ""
    reason: str = ""


class CogneeRecallItem(BaseModel):
    id: str
    content: str
    score: float = 0.0
    source: Literal["cognee_graph", "cognee_chunk"] = "cognee_chunk"
    dataset_id: str = ""
    dataset_name: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    raw: Any = None


class CogneeDocumentProgress(BaseModel):
    """本次摄入文档的抽取完成标记；不代表候选索引已安全提交。"""

    total: int = Field(ge=0)
    completed: int | None = Field(default=None, ge=0)
    fragments: int = Field(default=0, ge=0)
    fragments_completed: int | None = Field(default=None, ge=0)
    last_completed_at: float | None = None


class CogneePipelineProgress(BaseModel):
    """SDK 最近一次流水线报告；缺少计数表示尚未报告，不等于零。"""

    status: str = ""
    completed_items: int | None = Field(default=None, ge=0)
    total_items: int | None = Field(default=None, ge=0)
    current_stage: str = ""
    documents: CogneeDocumentProgress | None = None
    observation_error: str = ""


class CogneeDeletionProgress(BaseModel):
    """当前候选事务中的旧文档清理计数；完成仍须等待索引验收发布。"""

    total: int = Field(ge=0)
    completed: int = Field(default=0, ge=0)
    last_completed_at: float | None = None


class CogneeBatchProgress(BaseModel):
    """当前宿主批次观测，不参与提交、重试或恢复判断。"""

    stage: str
    items: int
    attempt: int
    dataset_name: str = ""
    started_at: float
    elapsed_seconds: float = 0
    stage_elapsed_seconds: float = 0
    quiet_seconds: float = 0
    last_change_at: float
    timeout_seconds: float = 0
    pipeline: CogneePipelineProgress | None = None
    progress_checked_at: float = 0
    progress_error: str = ""
    documents: CogneeDocumentProgress | None = None
    documents_checked_at: float = 0
    cleanup: CogneeDeletionProgress | None = None


class CogneeMaintenanceStatus(BaseModel):
    """唯一维护任务的模式与阶段；不参与索引提交或恢复判断。"""

    mode: Literal["cleanup", "compact"]
    phase: Literal["queued", "running"] = "queued"
    rounds_completed: int = 0
    old_versions_removed: int = 0
    bytes_reclaimed: int = 0


class CogneeSyncStatus(BaseModel):
    enabled: bool
    running: bool
    pending: int = 0
    failed: int = 0
    synced: int = 0
    processing: int = 0
    retrying: int = 0
    next_retry_at: float = 0
    extraction_resume_at: float = 0
    active: CogneeBatchProgress | None = None
    pause_requested: bool = False
    configuration_pending: bool = False
    configuration_error: str = ""
    last_error: str = ""
    publication: dict[str, Any] = Field(default_factory=dict)
    last_compact_at: float = 0.0
    last_compact_summary: str = ""
    maintenance: CogneeMaintenanceStatus | None = None
    # 写盘熔断暂停（投影认领与自动压缩暂缓，冷却到期自动恢复）
    paused: bool = False
    paused_until: float = 0.0
    pause_reason: str = ""
