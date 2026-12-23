"""路由层共享 Pydantic 模型。"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class CogneeIssueRequest(BaseModel):
    revision: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    action: Literal["retry", "skip"]


class CogneeChatModelUpdate(BaseModel):
    source: Optional[str] = None
    model_id: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    endpoint: Optional[str] = None
    api_version: Optional[str] = None
    instructor_mode: Optional[str] = None
    max_completion_tokens: Optional[int] = None
    reasoning_effort: Optional[str] = None
    extra_args: Optional[dict] = None


class CogneeEmbeddingModelUpdate(BaseModel):
    source: Optional[str] = None
    model_id: Optional[str] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    endpoint: Optional[str] = None
    dimensions: Optional[int] = None


class CogneeConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    sync_enabled: Optional[bool] = None
    recall_enabled: Optional[bool] = None
    project_memories_enabled: Optional[bool] = None
    project_graph_enabled: Optional[bool] = None
    data_root: Optional[str] = None
    dataset_prefix: Optional[str] = None
    timeout_seconds: Optional[float] = None
    pipeline_timeout_seconds: Optional[float] = None
    improve_interval_seconds: Optional[float] = None
    sync_interval_seconds: Optional[float] = None
    sync_batch_size: Optional[int] = None
    sync_max_documents_per_group: Optional[int] = None
    sync_max_characters_per_group: Optional[int] = None
    max_retries: Optional[int] = None
    compact_enabled: Optional[bool] = None
    compact_interval_seconds: Optional[float] = None
    compact_cleanup_interval_seconds: Optional[float] = None
    compact_cleanup_version_threshold: Optional[int] = None
    compact_cleanup_growth_mb: Optional[float] = None
    compact_max_versions_per_run: Optional[int] = None
    compact_cleanup_budget_seconds: Optional[float] = None
    compact_retention_days: Optional[float] = None
    write_breaker_enabled: Optional[bool] = None
    write_breaker_threshold_mb: Optional[float] = None
    write_breaker_window_seconds: Optional[float] = None
    write_breaker_cooldown_seconds: Optional[float] = None
    native_watchdog_enabled: Optional[bool] = None
    native_watchdog_restart_seconds: Optional[float] = None
    native_weight: Optional[float] = None
    cognee_weight: Optional[float] = None
    rrf_k: Optional[int] = None
    recall_pool_multiplier: Optional[int] = None
    search_types: Optional[list[str]] = None
    deep_search_types: Optional[list[str]] = None
    chat: Optional[CogneeChatModelUpdate] = None
    embedding: Optional[CogneeEmbeddingModelUpdate] = None


class CogneeBackfillRequest(BaseModel):
    limit: int = 0
    dry_run: bool = True


class CogneeImproveRequest(BaseModel):
    dataset_name: str
    review_conflicts: bool = False
    build_global_context_index: bool = True
