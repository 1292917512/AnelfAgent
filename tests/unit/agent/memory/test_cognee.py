"""Cognee 集成单元测试：客户端边界 / 同步 outbox / 协调器投影 / RRF 融合 / 定向检索。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.graph import add_verified_relation

from agent.memory.cognee.config import (
    CogneeChatModelConfig,
    CogneeConfig,
    CogneeEmbeddingModelConfig,
    load_cognee_config,
)
from agent.memory.cognee.coordinator import CogneeCoordinator
from agent.memory.cognee.fusion import datasets_for_projection, reciprocal_rank_fusion
from agent.memory.cognee.llm_bridge import CogneeConfigError
from agent.memory.cognee.sdk_client import SDKClient
from agent.memory.cognee.types import CogneeAvailability
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
from tests.helpers.cognee import FakeIndexTransactions


class CogneeClient(FakeIndexTransactions, SDKClient):
    """直接验证子进程中的 SDK 边界，不启动工作进程。"""

# ==================================================================
# CogneeClient 公共边界
# ==================================================================


@pytest.mark.parametrize("progress", [None, {"completed_items": 0, "total_items": 10, "current_stage": None}])
async def test_public_pipeline_progress_preserves_unknown_and_zero(progress):
    from uuid import UUID

    identity = "b56459b0-35aa-4cd2-b5a7-a4a070b735ae"
    read = AsyncMock(return_value={identity: {"status": "DATASET_PROCESSING_STARTED", "progress": progress}})
    client = CogneeClient(CogneeConfig())
    client._module = SimpleNamespace(datasets=SimpleNamespace(get_progress=read))
    client._configured = True
    result = await client.pipeline_progress(identity)
    assert result.completed_items == (0 if progress else None)
    assert result.total_items == (10 if progress else None)
    read.assert_awaited_once_with([UUID(identity)], pipeline_names=["cognify_pipeline"])


async def _observed_snapshot(monitor, read):
    await monitor.snapshot(read)
    if monitor._read_task is not None:
        await monitor._read_task
    return await monitor.snapshot(read)


async def test_progress_reads_are_cached_and_do_not_fake_activity_or_control_writes():
    from agent.memory.cognee.progress import ProjectionProgress
    from agent.memory.cognee.types import CogneePipelineProgress

    monitor = ProjectionProgress()
    read = AsyncMock(return_value=CogneePipelineProgress(completed_items=9, total_items=10))
    with monitor.batch([{"attempts": 1}]):
        monitor.stage("cognify", dataset_id="dataset", timeout=3600)
        first, second = await asyncio.gather(_observed_snapshot(monitor, read), _observed_snapshot(monitor, read))
        assert first.pipeline.completed_items == second.pipeline.completed_items == 9
        assert first.attempt == 2
        read.assert_awaited_once()
        monitor._changed -= 600
        monitor._read_after = 0
        same = await _observed_snapshot(monitor, read)
        assert same.last_change_at == first.last_change_at and same.quiet_seconds >= 600
        read.side_effect = TimeoutError("progress unavailable")
        monitor._read_after = 0
        failed = await _observed_snapshot(monitor, read)
        assert "progress unavailable" in failed.progress_error
        assert failed.pipeline.completed_items == 9  # 保留快照并标记不可用，不伪造零进度。
        monitor.stage("replace_projection")
        committed = await _observed_snapshot(monitor, read)
        assert committed.stage == "replace_projection" and committed.pipeline is None
    assert await _observed_snapshot(monitor, read) is None


async def test_cleanup_progress_advances_only_on_success_and_does_not_change_stage_timer():
    from agent.memory.cognee.progress import ProjectionProgress

    monitor = ProjectionProgress()
    read = AsyncMock()
    with monitor.batch([{}]):
        monitor.stage("replace_projection")
        monitor.cleanup(2)
        initial = await _observed_snapshot(monitor, read)
        assert initial.cleanup.total == 2 and initial.cleanup.completed == 0
        monitor._stage_started -= 600
        monitor._changed -= 600
        monitor.deleted()
        advanced = await _observed_snapshot(monitor, read)
        assert advanced.cleanup.completed == 1 and advanced.cleanup.last_completed_at
        assert advanced.quiet_seconds < 1 and advanced.stage_elapsed_seconds >= 600
        read.assert_not_awaited()  # 管理页不为清理进度读取正在写入的原生图。
        monitor.deleted()
        with pytest.raises(RuntimeError, match="超出"):
            monitor.deleted()
        assert (await _observed_snapshot(monitor, read)).cleanup.completed == 2
        monitor.stage("enhance")
        assert (await _observed_snapshot(monitor, read)).cleanup is None
    with monitor.batch([{}]):
        assert (await _observed_snapshot(monitor, read)).cleanup is None


async def test_late_progress_response_cannot_leak_into_next_batch():
    from agent.memory.cognee.progress import ProjectionProgress
    from agent.memory.cognee.types import CogneePipelineProgress

    monitor = ProjectionProgress()
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(_):
        entered.set()
        await release.wait()
        return CogneePipelineProgress(completed_items=9, total_items=10)

    with monitor.batch([{}]):
        monitor.stage("cognify", dataset_id="old")
        first = await monitor.snapshot(read)
        await asyncio.wait_for(entered.wait(), 1)
        assert first.items == 1 and first.pipeline is None
        request = monitor._read_task
    with monitor.batch([{}, {}]):
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        result = await monitor.snapshot(read)
        assert result.items == 2 and result.pipeline is None and result.stage == "prepare"


async def test_actual_progress_ignores_sdk_ticks_and_preserves_failed_observation():
    from agent.memory.cognee.progress import ProjectionProgress
    from agent.memory.cognee.types import CogneeDocumentProgress, CogneePipelineProgress

    monitor = ProjectionProgress()
    docs = CogneeDocumentProgress(total=202, completed=14, fragments=202, fragments_completed=14,
                                 last_completed_at=1000)
    read = AsyncMock(return_value=CogneePipelineProgress(completed_items=1, total_items=2885, documents=docs))
    with monitor.batch([{}]):
        monitor.stage("cognify", dataset_id="dataset", documents={"new": True})
        first = await _observed_snapshot(monitor, read)
        read.assert_awaited_once_with("dataset", documents={"new": True})
        monitor._changed -= 400
        monitor._read_after = 0
        read.return_value = CogneePipelineProgress(completed_items=144, total_items=2885, documents=docs)
        same = await _observed_snapshot(monitor, read)
        assert same.last_change_at == first.last_change_at and same.quiet_seconds >= 400
        monitor._read_after = 0
        read.return_value = CogneePipelineProgress(documents=docs.model_copy(update={
            "completed": 22, "fragments_completed": 22, "last_completed_at": 1042}))
        advanced = await _observed_snapshot(monitor, read)
        assert advanced.quiet_seconds < 1 and advanced.documents.completed == 22
        checked = advanced.documents_checked_at
        monitor._read_after = 0
        read.return_value = CogneePipelineProgress(observation_error="documents: database busy")
        failed = await _observed_snapshot(monitor, read)
        assert failed.documents.completed == 22 and failed.documents_checked_at == checked
        assert "database busy" in failed.progress_error
        monitor.stage("verify")
        assert (await _observed_snapshot(monitor, read)).documents.completed == 22
        monitor.stage("add")
        assert (await _observed_snapshot(monitor, read)).documents is None


async def test_document_progress_queries_only_selected_ids_without_writes(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4

    import cognee.infrastructure.databases.relational as relational
    from cognee.modules.data.models import Data
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from agent.memory.cognee.sdk_progress import document_progress

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'progress.db'}")
    identity, other = uuid4(), uuid4()
    ids = [uuid4() for _ in range(403)]
    stamp = datetime(2026, 10, 23, 3, 57, 21)
    rows = [{"id": item, "dataset_id": identity, "pipeline_status": {
        "cognify_pipeline": {str(identity): "DATA_ITEM_PROCESSING_COMPLETED"}}, "updated_at": stamp} for item in ids]
    rows[0]["pipeline_status"] = {"cognify_pipeline": {str(identity): "DATA_ITEM_PROCESSING_STARTED"}}
    rows[1]["dataset_id"] = other
    # 未选择的旧文档不能影响分子、分母或最近完成时间。
    rows[-1]["updated_at"] = datetime(2030, 1, 1)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Data.__table__.create)
            await connection.execute(Data.__table__.insert(), rows)
        statements = []
        event.listen(engine.sync_engine, "before_cursor_execute", lambda conn, cursor, statement, params, ctx, many:
                     statements.append(statement))
        monkeypatch.setattr(relational, "get_relational_engine", lambda: SimpleNamespace(
            get_async_session=async_sessionmaker(engine)))
        selected = {str(item): True for item in ids[:-1]}
        selected[str(uuid4())] = False  # 尚不存在的目标也不能伪报完成。
        result = await document_progress(str(identity), selected)
        assert result.total == 403 and result.completed == result.fragments_completed == 400
        assert result.fragments == 402
        assert result.last_completed_at == stamp.replace(tzinfo=timezone.utc).timestamp()
        assert len(statements) == 2 and all(sql.lstrip().startswith("SELECT") for sql in statements)
    finally:
        await engine.dispose()


async def test_document_observation_survives_public_sdk_progress_failure(monkeypatch):
    from agent.memory.cognee import sdk_progress
    from agent.memory.cognee.types import CogneeDocumentProgress

    client = CogneeClient(CogneeConfig())
    monkeypatch.setattr(client, "_call", AsyncMock(side_effect=TimeoutError("SDK report late")))
    result = CogneeDocumentProgress(total=2, completed=1, fragments=2, fragments_completed=1)
    monkeypatch.setattr(sdk_progress, "document_progress", AsyncMock(return_value=result))
    read = await client.pipeline_progress("b56459b0-35aa-4cd2-b5a7-a4a070b735ae", {"one": True})
    assert read.documents == result and "SDK report late" in read.observation_error


@pytest.mark.parametrize("serialized", [False, True])
def test_chunk_external_metadata_is_restored_from_sdk_storage(serialized: bool) -> None:
    import json

    from agent.memory.cognee.sdk_client import _normalize_recall

    metadata = {"anelf_memory_id": "7", "anelf_attribution": {"tags": ["future:value"], "sensitivity": "private"}}
    results = _normalize_recall([{"kind": "chunk", "text": "原文", "raw": {
        "external_metadata": json.dumps(metadata) if serialized else metadata,
    }}])
    assert results[0].metadata == metadata

class _FakeConfig:
    def system_root_directory(self, _path: str) -> None:
        return None

    def data_root_directory(self, _path: str) -> None:
        return None

    def set_llm_config(self, _config: dict) -> None:
        return None

    def set_embedding_config(self, _config: dict) -> None:
        return None


def _configure_without_models(
    client: CogneeClient, module: SimpleNamespace,
) -> Callable[[], Awaitable[None]]:
    async def configure() -> None:
        client._module = module
        client._configured = True

    return configure


@pytest.mark.parametrize("expire_total", [False, True])
async def test_client_distinguishes_internal_timeout_from_pipeline_deadline(expire_total):
    cancelled = asyncio.Event()
    source = TimeoutError("provider timed out")

    async def cognify(**_kwargs):
        if not expire_total:
            raise source
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = CogneeClient(CogneeConfig())
    client._configured = True
    client._module = SimpleNamespace(cognify=cognify)
    with pytest.raises(TimeoutError) as caught:
        await client._call("cognify", timeout=0.01 if expire_total else 120)
    if expire_total:
        assert "总时限已到" in str(caught.value)
        assert cancelled.is_set()
    else:
        assert "内部步骤超时" in str(caught.value)
        assert "provider timed out" in str(caught.value)
        assert caught.value.__cause__ is source


async def test_client_preserves_caller_context_and_propagates_cancellation():
    context = ContextVar("cognee_call_test", default="host")
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def cognify(**_kwargs):
        context.set("pipeline")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    client = CogneeClient(CogneeConfig())
    client._configured = True
    client._module = SimpleNamespace(cognify=cognify)

    async def caller():
        try:
            await client.cognify()
        finally:
            assert context.get() == "host"

    task = asyncio.create_task(caller())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_client_normalizes_public_recall(monkeypatch, tmp_path) -> None:
    async def recall(_query: str, **_kwargs):
        return [{
            "source": "graph",
            "text": "graph answer",
            "score": 0.9,
            "dataset_name": "anelf_global",
            "metadata": {"chunk_id": "chunk-1"},
        }]

    fake = SimpleNamespace(
        __version__="1.3.0",
        config=_FakeConfig(),
        recall=recall,
        SearchType=SimpleNamespace(CHUNKS="CHUNKS"),
    )
    client = CogneeClient(CogneeConfig(
        enabled=True,
        data_root=str(tmp_path),
    ))
    monkeypatch.setattr(
        CogneeClient,
        "installed",
        property(lambda _self: True),
    )
    monkeypatch.setattr(client, "_import_cognee", lambda: fake)
    monkeypatch.setattr(client, "_configure", _configure_without_models(client, fake))

    availability = await client.initialize()
    results = await client.recall("query")

    assert availability.ready
    assert availability.version == "1.3.0"
    assert results[0].id == "cognee:chunk-1"
    assert results[0].content == "graph answer"


@pytest.mark.asyncio
async def test_list_datasets_degrades_when_database_not_created(monkeypatch, tmp_path) -> None:
    """重建清场后引擎待重启的中间态：数据集查询降级为空列表而非 500。"""

    class DatabaseNotCreatedError(Exception):
        pass

    async def list_datasets():
        raise DatabaseNotCreatedError("The database has not been created yet.")

    fake = SimpleNamespace(
        __version__="1.3.0",
        config=_FakeConfig(),
        datasets=SimpleNamespace(list_datasets=list_datasets),
    )
    client = CogneeClient(CogneeConfig(
        enabled=True,
        data_root=str(tmp_path),
    ))
    monkeypatch.setattr(
        CogneeClient,
        "installed",
        property(lambda _self: True),
    )
    monkeypatch.setattr(client, "_import_cognee", lambda: fake)
    monkeypatch.setattr(client, "_configure", _configure_without_models(client, fake))

    await client.initialize()

    assert await client.list_datasets() == []


def test_wal_recovery_patch_defaults_to_tolerant() -> None:
    """WAL 容错补丁：默认注入 throw_on_wal_replay_failure=False 且幂等。"""
    from agent.memory.cognee.ladybug_guard import _patch_wal_recovery

    class _FakeDatabase:
        def __init__(self, database_path=None, **kwargs) -> None:
            self.database_path = database_path
            self.throw_on_wal_replay_failure = kwargs.get(
                "throw_on_wal_replay_failure", True,
            )

    class _FakeAdapterModule:
        Database = _FakeDatabase

    _patch_wal_recovery(_FakeAdapterModule)
    patched = _FakeAdapterModule.Database

    assert patched is not _FakeDatabase
    assert getattr(patched, "_anel_wal_tolerant", False)
    assert issubclass(patched, _FakeDatabase)
    assert patched("/tmp/x.lbug").throw_on_wal_replay_failure is False
    explicit = patched("/tmp/x.lbug", throw_on_wal_replay_failure=True)
    assert explicit.throw_on_wal_replay_failure is True

    # 幂等：重复调用不再二次包装
    _patch_wal_recovery(_FakeAdapterModule)
    assert _FakeAdapterModule.Database is patched


def test_installed_sdk_supports_host_contract(monkeypatch) -> None:
    import cognee

    from agent.memory.cognee.sdk_contract import validate_sdk

    validate_sdk(cognee)
    monkeypatch.setattr(cognee, "recall", lambda query: None)
    with pytest.raises(RuntimeError, match="recall"):
        validate_sdk(cognee)


@pytest.mark.asyncio
async def test_disabled_client_never_imports_optional_package(monkeypatch) -> None:
    client = CogneeClient(CogneeConfig(enabled=False))

    def fail_import():
        raise AssertionError("disabled client must remain lazy")

    monkeypatch.setattr(client, "_import_cognee", fail_import)
    availability = await client.initialize()

    assert not availability.ready
    assert not availability.enabled


def test_config_resolves_absolute_windows_storage_path(tmp_path) -> None:
    config = CogneeConfig(data_root=str(tmp_path))
    assert config.absolute_data_root == str(tmp_path.resolve())


@pytest.mark.parametrize("saved", [None, {}, {"enabled": False}, {"enabled": True}])
def test_config_defaults_on_and_preserves_explicit_choice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, saved: dict[str, bool] | None,
) -> None:
    path = tmp_path / "cognee.json"
    monkeypatch.setattr("core.path.ConfigPaths.COGNEE_CONFIG", str(path))
    if saved is not None:
        path.write_text(json.dumps(saved), encoding="utf-8")

    config = load_cognee_config()

    assert config.enabled is (saved or {}).get("enabled", True)
    assert config.chat.source == config.embedding.source == "auto"
    assert config.compact_max_versions_per_run == 1000
    assert config.compact_cleanup_budget_seconds == 120
    assert config.compact_cleanup_version_threshold == 1000 and config.compact_cleanup_growth_mb == 256
    config.compact_max_versions_per_run = 0
    config.compact_cleanup_budget_seconds = -1
    config.compact_cleanup_version_threshold = -1
    config.compact_cleanup_growth_mb = -1
    config.normalized()
    assert config.compact_max_versions_per_run == 1
    assert config.compact_cleanup_budget_seconds == 0
    assert config.compact_cleanup_version_threshold == config.compact_cleanup_growth_mb == 0


@pytest.mark.asyncio
async def test_client_waits_for_models_then_initializes_without_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    client = CogneeClient(CogneeConfig(data_root=str(tmp_path / "cognee")))
    fake = SimpleNamespace(__version__="1.6.2", config=_FakeConfig())

    def import_cognee() -> SimpleNamespace:
        client._module = fake
        return fake

    importer = Mock(side_effect=import_cognee)
    chat = Mock(side_effect=CogneeConfigError("请配置聊天模型"))
    embedding = Mock(return_value=None)
    monkeypatch.setattr(CogneeClient, "installed", property(lambda _self: True))
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: object())
    monkeypatch.setattr("agent.memory.cognee.model_config.resolve_chat_llm_config", chat)
    monkeypatch.setattr("agent.memory.cognee.model_config.resolve_embedding_llm_config", embedding)
    monkeypatch.setattr(client, "_import_cognee", importer)

    availability = await client.initialize()
    assert availability.enabled and availability.configuration_required
    assert not availability.ready
    importer.assert_not_called()

    chat.side_effect = None
    chat.return_value = {"llm_provider": "openai", "llm_model": "test-chat"}
    availability = await client.initialize()
    assert availability.configuration_required
    assert "Embedding" in availability.reason
    importer.assert_not_called()
    assert not (tmp_path / "cognee").exists()

    embedding.return_value = {"embedding_provider": "openai", "embedding_model": "test-embed"}
    availability = await client.initialize()
    assert availability.ready and not availability.configuration_required
    assert availability.reason == ""
    importer.assert_called_once()
    assert client.resolved_info["embedding"]["model"] == "test-embed"


@pytest.mark.parametrize("reconfigure", [False, True])
async def test_client_serializes_initialization_and_applies_latest_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reconfigure: bool,
) -> None:
    def config(model: str) -> CogneeConfig:
        return CogneeConfig(
            data_root=str(tmp_path / model),
            chat=CogneeChatModelConfig(source="custom", provider="openai", model=model),
            embedding=CogneeEmbeddingModelConfig(source="custom", model="embedding"),
        )

    client = CogneeClient(config("initial"))
    module = SimpleNamespace(config=Mock())
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    imports = []

    def load() -> SimpleNamespace:
        if client._module is None:
            imports.append(True)
            loop.call_soon_threadsafe(started.set)
            if not release.wait(5):
                raise TimeoutError("test import was not released")
            client._module = module
        return module

    monkeypatch.setattr(CogneeClient, "installed", property(lambda _self: True))
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: object())
    monkeypatch.setattr(client, "_import_cognee", load)
    first = asyncio.create_task(client.initialize())
    second = asyncio.create_task(client.initialize())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        if reconfigure:
            client.reconfigure(config("updated"))
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        assert all(result.ready for result in results)
        assert len(imports) == 1
        module.config.set_llm_config.assert_called_once()
        payload = module.config.set_llm_config.call_args.args[0]
        expected = "updated" if reconfigure else "initial"
        assert payload["llm_model"] == f"openai/{expected}"
        module.config.system_root_directory.assert_called_once_with(str(tmp_path / expected / "system"))
    finally:
        release.set()
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


# ==================================================================
# 同步 outbox（MemoryStore cognee 投影队列）
# ==================================================================


@pytest.mark.asyncio
async def test_memory_write_and_projection_are_persisted_together(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content="remember this",
            tags=["user:42"],
        ))

        entry = await store.get(memory_id)
        batch = await store.claim_cognee_sync_batch(10)

        assert entry is not None
        assert len(batch) == 1
        assert batch[0]["entry_kind"] == "memory"
        assert batch[0]["entry_id"] == memory_id
        assert batch[0]["operation"] == "upsert"
        assert batch[0]["payload"]["content"] == "remember this"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_projection_failure_can_be_retried(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content="retry me",
        ))
        item = (await store.claim_cognee_sync_batch(1))[0]

        await store.fail_cognee_sync(
            item["queue_id"],
            "temporary",
            max_retries=1,
            retry_delay_seconds=1,
        )
        status = await store.get_cognee_sync_status()
        retried = await store.retry_failed_cognee_sync()

        assert memory_id > 0
        assert status["failed"] == 1
        assert retried == 1
        assert (await store.get_cognee_sync_status())["pending"] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_delete_queues_projection_cleanup(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content="delete me",
        ))
        first = (await store.claim_cognee_sync_batch(1))[0]
        await store.complete_cognee_sync(
            first["queue_id"],
            memory_id,
            dataset_name="anelf_global",
            dataset_id="dataset-id",
            data_id="data-id",
        )

        assert await store.delete(memory_id)
        deletion = (await store.claim_cognee_sync_batch(1))[0]

        assert deletion["operation"] == "delete"
        mapping = await store.get_cognee_mapping(memory_id)
        assert mapping is not None
        assert mapping["data_id"] == "data-id"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_reset_cognee_projection_clears_queue_and_mappings(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content="to be reset",
        ))
        item = (await store.claim_cognee_sync_batch(1))[0]
        await store.complete_cognee_sync(
            item["queue_id"],
            memory_id,
            dataset_name="anelf_global",
            dataset_id="dataset-id",
            data_id="data-id",
        )
        # 一条已同步映射 + 一条待处理队列（delete 操作）
        await store.delete(memory_id)
        before = await store.get_cognee_sync_status()
        assert before["synced"] == 1
        assert before["pending"] == 1

        cleared = await store.reset_cognee_projection()

        assert cleared == {"queue": 1, "mappings": 1}
        after = await store.get_cognee_sync_status()
        assert after == {"pending": 0, "failed": 0, "synced": 0}
        assert await store.get_cognee_mapping(memory_id) is None
    finally:
        await store.close()


# ==================================================================
# CogneeCoordinator 投影与删除
# ==================================================================

class _FakeCogneeClient(FakeIndexTransactions):
    def __init__(self) -> None:
        self.ready = True
        self.projection_ready = True
        self.projection_namespace = ""
        self.items: list[dict] = []
        self.deleted: list[tuple[str, str]] = []

    def quiesce(self) -> None:
        self.ready = False

    async def close(self) -> None:
        self.ready = False

    async def initialize(self) -> CogneeAvailability:
        return CogneeAvailability(
            installed=True, enabled=True, ready=self.ready,
            configuration_required=not self.ready,
            reason="" if self.ready else "请配置模型",
        )

    async def make_data_item(self, data: str, *, label: str, external_metadata: dict, dataset_name: str = "", node_set: list[str] | None = None):
        entry_id = external_metadata.get("anelf_memory_id") or external_metadata["anelf_graph_node_id"]
        return {"data": data, "label": label, "external_metadata": external_metadata, "data_id": f"data-{entry_id}", "node_set": node_set or []}

    async def add(self, data, **kwargs):
        self.items.extend(data)
        dataset = next(row for row in await self.list_datasets() if row.name == kwargs["dataset_name"])
        return SimpleNamespace(dataset_id=dataset.id)

    async def cognify(self, **_kwargs):
        return None

    async def pipeline_progress(self, _dataset_id, documents=None):
        from agent.memory.cognee.types import CogneePipelineProgress

        return CogneePipelineProgress()

    async def improve(self, **_kwargs):
        return {"stages": [{"stage": "global_context_index", "status": "completed"}]}

    async def list_datasets(self):
        return [SimpleNamespace(id="dataset-id", name="anelf_global")]

    async def available_datasets(self, names):
        return names

    async def list_data(self, _dataset_id):
        return [
            SimpleNamespace(
                id=f"data-{item['external_metadata']['anelf_memory_id']}",
                external_metadata=item["external_metadata"],
            )
            for item in self.items
        ]

    async def delete_data(self, dataset_id, data_id, **_kwargs):
        self.deleted.append((str(dataset_id), str(data_id)))


@pytest.mark.asyncio
async def test_start_prepares_dataset_directory_without_running_recall(monkeypatch, tmp_path, store):
    client = CogneeClient(CogneeConfig(data_root=str(tmp_path), sync_enabled=False))
    monkeypatch.setattr(client, "initialize", AsyncMock(return_value=CogneeAvailability(
        installed=True, enabled=True, ready=True,
    )))
    datasets = AsyncMock(return_value=[{"name": "anelf_global"}])
    monkeypatch.setattr(client, "list_datasets", datasets)
    recall = AsyncMock()
    monkeypatch.setattr(client, "recall", recall)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", Mock())
    coordinator = CogneeCoordinator(store, client, client.config)
    try:
        await coordinator.start()
        assert await client.available_datasets(["anelf_global", "missing"]) == ["anelf_global"]
        datasets.assert_awaited_once()
        recall.assert_not_awaited()
    finally:
        await coordinator.close()


@pytest.mark.asyncio
async def test_worker_preserves_pending_until_models_are_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, store: MemoryStore,
) -> None:
    store.set_cognee_projection_enabled(True)
    memory_id = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="waiting"))
    client = _FakeCogneeClient()
    client.ready = False
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path)))
    idle = asyncio.Event()
    projected = asyncio.Event()
    process_batch = coordinator._process_entries

    async def mark_idle() -> None:
        idle.set()

    async def process_and_notify(batch: list[dict[str, Any]]) -> None:
        await process_batch(batch)
        projected.set()

    claim = AsyncMock(wraps=store.claim_cognee_sync_batch)
    monkeypatch.setattr(store, "claim_cognee_sync_batch", claim)
    monkeypatch.setattr(coordinator, "_open_idle_window", mark_idle)
    monkeypatch.setattr(coordinator, "_process_entries", process_and_notify)
    monkeypatch.setattr(coordinator, "_maybe_compact", AsyncMock())
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", Mock())
    try:
        await coordinator.start()
        await asyncio.wait_for(idle.wait(), timeout=5)
        claim.assert_not_awaited()
        status = await coordinator.status()
        assert status.pending == 1 and status.failed == 0 and status.last_error == ""

        client.ready = True
        coordinator.wake()
        await asyncio.wait_for(projected.wait(), timeout=5)
        mapping = await store.get_cognee_mapping(memory_id)
        assert mapping is not None
        assert mapping["data_id"] == f"data-{memory_id}"
    finally:
        await coordinator.close()


@pytest.mark.parametrize("failure_stage", ["projection", "catalog"])
async def test_startup_failure_remains_observable_and_worker_resumes_without_losing_queue(
    store: MemoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_stage: str,
) -> None:
    store.set_cognee_projection_enabled(True)
    memory_id = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="preserved after moving"))
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path)))
    resume = asyncio.Event()
    idle = asyncio.Event()
    started = False
    initialize_client = client.initialize
    initialize_projection = coordinator.rebuild.initialize
    projection_attempts = 0

    async def initialize() -> CogneeAvailability:
        if started:
            await resume.wait()
        return await initialize_client()

    async def prepare_projection(config: CogneeConfig) -> None:
        nonlocal projection_attempts
        projection_attempts += 1
        if failure_stage == "projection" and projection_attempts == 1:
            raise ValueError("moved projection has not been validated")
        await initialize_projection(config)

    async def mark_idle() -> None:
        idle.set()

    monkeypatch.setattr(client, "initialize", initialize)
    monkeypatch.setattr(coordinator.rebuild, "initialize", prepare_projection)
    if failure_stage == "catalog":
        monkeypatch.setattr(client, "available_datasets", AsyncMock(side_effect=OSError("moved catalog is locked")))
    monkeypatch.setattr(coordinator, "_open_idle_window", mark_idle)
    monkeypatch.setattr(coordinator, "_maybe_compact", AsyncMock())
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", Mock())
    try:
        await coordinator.start()
        started = True
        before = await coordinator.status()
        assert before.running and before.pending == 1 and before.failed == 0
        assert "moved" in before.last_error
        assert (await store.get(memory_id)).content == "preserved after moving"
        resume.set()
        coordinator.wake()
        await asyncio.wait_for(idle.wait(), timeout=5)
        after = await coordinator.status()
        assert after.running and after.pending == 0 and after.failed == 0 and after.last_error == ""
        assert await store.get_cognee_mapping(memory_id) is not None
    finally:
        resume.set()
        await coordinator.close()


async def test_retry_restarts_missing_consumer_but_preserves_explicit_pause(
    store: MemoryStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path)))
    entered = asyncio.Event()
    wait = asyncio.Event()

    async def consume() -> None:
        entered.set()
        await wait.wait()

    monkeypatch.setattr(coordinator, "_worker", consume)
    try:
        await coordinator.retry_failed()
        await asyncio.wait_for(entered.wait(), timeout=5)
        task = coordinator._task
        await coordinator.retry_failed()
        assert coordinator._task is task
        coordinator.config.sync_enabled = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await coordinator.retry_failed()
        assert not coordinator.is_running
        coordinator.quiesce()
        with pytest.raises(RuntimeError, match="关停"):
            await coordinator.start()
    finally:
        wait.set()
        await coordinator.close()


@pytest.mark.asyncio
async def test_coordinator_projects_and_deletes_memory(tmp_path) -> None:
    from agent.memory.provenance import note_origin

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(
        store,
        client,
        CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC,
            content="projected",
            tags=["topic:deployment"], source="auto_capture",
            metadata={**note_origin("user_qq:1"), "sensitivity": "private"},
        ))
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))

        attribution = client.items[0]["external_metadata"]["anelf_attribution"]
        assert attribution["tags"] == ["topic:deployment"]
        assert attribution["sensitivity"] == "private"
        assert attribution["provenance"]["origins"][0]["scope"] == "user_qq:1"
        assert client.items[0]["data"] == "projected"
        assert attribution["provenance"]["anelf_memory_id"] == str(memory_id)

        mapping = await store.get_cognee_mapping(memory_id)
        assert mapping is not None
        assert mapping["dataset_id"] == "dataset-id"
        assert mapping["data_id"] == f"data-{memory_id}"

        await store.delete(memory_id)
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))

        assert client.deleted[-1] == ("dataset-id", f"data-{memory_id}")
        assert await store.get_cognee_mapping(memory_id) is None
    finally:
        await store.close()


async def test_unmapped_delete_completes_without_index_transaction(store, tmp_path, monkeypatch):
    store.set_cognee_projection_enabled(True)
    node = await store.graph.upsert_node("topic:未同步即删除")
    await store.graph.set_node_archived(node["node_key"], True)
    client = _FakeCogneeClient()
    transaction = Mock(side_effect=AssertionError("empty delete must not start a publication"))
    monkeypatch.setattr(client, "write_transaction", transaction)
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path)))
    await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
    assert not coordinator.writer.last_error
    assert (await store.get_cognee_sync_status())["pending"] == 0
    assert not client.deleted
    transaction.assert_not_called()


async def test_unchanged_source_does_not_enqueue_neighbors_and_forced_repair_still_runs(store, tmp_path):
    store.set_cognee_projection_enabled(True)
    mid = await store.add(MemoryEntry(content="阿辰喜欢茶", memory_type=MemoryType.SEMANTIC))
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path)))
    await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
    await add_verified_relation(store.graph, "person:阿辰", "喜欢", "topic:茶", source_memory_id=mid)
    db = await store._conn.get_db()
    await db.execute("DELETE FROM cognee_sync_queue")
    await db.commit()
    from agent.memory.store._shared import entry_projection_payload

    payload = entry_projection_payload(await store.get(mid), mid)
    async with store._conn.tx(db):
        await store._cognee.enqueue_sync(db, mid, "upsert", payload)
    assert not await store.claim_cognee_sync_batch(10)
    async with store._conn.tx(db):
        await store._cognee.enqueue_sync(db, mid, "upsert", payload, force=True)
    batch = await store.claim_cognee_sync_batch(10)
    memory_batch = [item for item in batch if item["entry_kind"] == "memory"]
    assert memory_batch[0]["payload"]["force"] is True
    assert len(batch) == 3
    await coordinator._process_batch(memory_batch)
    assert len(client.items) == 2


class _GraphFakeClient(_FakeCogneeClient):
    """图谱投影假客户端（按 anelf_graph_node_id 反解数据 ID；含 per-scope 关系数据集）。"""

    async def list_datasets(self):
        digest_1 = hashlib.sha256(b"qq:1").hexdigest()[:16]
        digest_2 = hashlib.sha256(b"qq:2").hexdigest()[:16]
        return [
            SimpleNamespace(id="rel-dataset-id", name="anelf_relations"),
            SimpleNamespace(id="rel-qq-1", name=f"anelf_relations_user_{digest_1}"),
            SimpleNamespace(id="rel-qq-2", name=f"anelf_relations_user_{digest_2}"),
        ]

    async def list_data(self, _dataset_id):
        return [
            SimpleNamespace(
                id=f"data-{item['external_metadata']['anelf_graph_node_id']}",
                external_metadata=item["external_metadata"],
            )
            for item in self.items
        ]


@pytest.mark.asyncio
async def test_coordinator_projects_graph_nodes(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _GraphFakeClient()
    coordinator = CogneeCoordinator(
        store,
        client,
        CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        edge = await add_verified_relation(store.graph,
            "user:qq:1", "朋友", "user:qq:2",
            subject_label="阿辰", object_label="老王", evidence="常一起吃饭",
        )
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))

        # 实体身份由完整 NodeSet 表达，所有关系进入同一内容分区。
        expected = {edge["subject"]["id"]: "anelf_relations", edge["object"]["id"]: "anelf_relations"}
        for node_id, dataset_name in expected.items():
            mapping = await store.get_cognee_mapping(node_id, entry_kind="graph_node")
            assert mapping is not None
            assert mapping["dataset_name"] == dataset_name
            assert mapping["data_id"] == f"data-{node_id}"
        assert any("朋友" in item["data"] and "老王" in item["data"] for item in client.items)

        # 节点归档 → 删除其投影（按 mapping 指向的数据集路由）
        await store.graph.set_node_archived("user:qq:2", True)
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        assert ("rel-dataset-id", f"data-{edge['object']['id']}") in client.deleted
        assert await store.get_cognee_mapping(
            edge["object"]["id"], entry_kind="graph_node",
        ) is None
    finally:
        await store.close()


# ==================================================================
# 内容指纹跳过（防无效变更重跑图谱抽取）
# ==================================================================

@pytest.mark.asyncio
async def test_unchanged_upsert_skips_enqueue_after_sync(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(
        store, client, CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="stable content",
        ))
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        mapping = await store.get_cognee_mapping(memory_id)
        assert mapping is not None
        assert mapping["content_hash"]

        # importance 漂移：内容指纹未变 → 不入队、不重跑管线
        await store.update_importance(memory_id, 0.9)
        assert await store.claim_cognee_sync_batch(10) == []
        assert len(client.items) == 1

        # 真实内容变更仍正常入队与重投影
        entry = await store.get(memory_id)
        assert entry is not None
        entry.content = "changed content"
        await store.update(entry)
        batch = await store.claim_cognee_sync_batch(10)
        assert len(batch) == 1
        await coordinator._process_batch(batch)
        assert len(client.items) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_backfill_bypasses_fingerprint_skip(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="backfill me",
        ))
        item = (await store.claim_cognee_sync_batch(1))[0]
        await store.complete_cognee_sync(
            item["queue_id"], memory_id,
            dataset_name="anelf_global", dataset_id="dataset-id", data_id="data-id",
            content_hash="fingerprint",
        )
        assert (await store.get_cognee_sync_status())["pending"] == 0

        # 回填是显式修复语义：指纹一致也必须重新入队
        queued = await store.enqueue_cognee_backfill(limit=0)

        assert queued == 1
        assert (await store.get_cognee_sync_status())["pending"] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_processing_entry_blocks_fingerprint_skip(tmp_path, monkeypatch) -> None:
    """抽取不阻塞原生写入；在途旧内容发布后，新更新仍可消费且最终映射一致。"""
    from agent.memory.store._shared import (
        entry_projection_payload,
        projection_content_hash,
    )

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(
        store, client, CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="version A",
        ))
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))

        # 变更为 B 并被 worker 认领（processing）
        entry = await store.get(memory_id)
        assert entry is not None
        entry.content = "version B"
        await store.update(entry)
        inflight = await store.claim_cognee_sync_batch(1)
        assert len(inflight) == 1
        entered, release = asyncio.Event(), asyncio.Event()
        cognify = client.cognify

        async def extract(**kwargs):
            entered.set()
            await release.wait()
            return await cognify(**kwargs)

        monkeypatch.setattr(client, "cognify", extract)
        task = asyncio.create_task(coordinator._process_batch(inflight))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert coordinator._projection_lock.locked()
            # 指纹回到 A，但在途抽取持有 B：更新须立即落库并保留后续任务。
            entry.content = "version A"
            await asyncio.wait_for(store.update(entry), 5)
            assert not task.done()
        finally:
            release.set()
            await asyncio.wait_for(task, 5)
        assert (await store.get_cognee_sync_status())["pending"] == 1
        pending = await store.claim_cognee_sync_batch(10)
        assert [item["entry_id"] for item in pending] == [memory_id]

        # 两个批次顺序落地后，映射指纹与当前内容一致
        await coordinator._process_batch(pending)
        current = entry_projection_payload(await store.get(memory_id), memory_id)
        mapping = await store.get_cognee_mapping(memory_id)
        assert mapping is not None
        assert mapping["content_hash"] == projection_content_hash(current)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_graph_unchanged_document_skips_reprojection(tmp_path) -> None:
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _GraphFakeClient()
    coordinator = CogneeCoordinator(
        store, client, CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        await add_verified_relation(store.graph,
            "user:qq:1", "朋友", "user:qq:2",
            subject_label="阿辰", object_label="老王", evidence="常一起吃饭",
        )
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        projected = len(client.items)
        assert projected == 2

        # 同一条边以相同参数重复写入（ON CONFLICT 仅刷强度/证据，值不变）：
        # 两端节点邻域文档指纹未变 → 消费侧跳过，不重跑 add/cognify
        await add_verified_relation(store.graph,
            "user:qq:1", "朋友", "user:qq:2", evidence="常一起吃饭",
        )
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))

        assert len(client.items) == projected
        assert (await store.get_cognee_sync_status())["pending"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_graph_strength_drift_skips_reprojection(tmp_path) -> None:
    """强度变化跳过投影，证据变化必须更新。"""
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    client = _GraphFakeClient()
    coordinator = CogneeCoordinator(
        store, client, CogneeConfig(enabled=True, sync_enabled=True),
    )
    try:
        await add_verified_relation(store.graph, "user:qq:1", "朋友", "user:qq:2", strength=0.5, evidence="稳定来源")
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        assert len(client.items) == 2

        # 仅强度变化不重投影
        await add_verified_relation(store.graph,
            "user:qq:1", "朋友", "user:qq:2", strength=0.9, evidence="稳定来源",
        )
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        assert len(client.items) == 2

        # 邻域结构真实变化（新增边）：仍正常重投影
        await add_verified_relation(store.graph, "user:qq:1", "同事", "user:qq:3")
        await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
        assert len(client.items) == 4
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_goal_memory_is_not_projected(tmp_path) -> None:
    """计划状态 JSON 不投影 cognee；存量映射转为 delete 清理。"""
    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        # 新增 goal 记忆：不产生任何投影队列条目
        goal_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content='{"goal_id": "g1"}', source="goal",
        ))
        assert await store.claim_cognee_sync_batch(10) == []
        assert await store.get_cognee_mapping(goal_id) is None

        # 模拟历史遗留：已有投影映射的 goal 再次写入 → 转为 delete 清理旧投影
        normal_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="normal", source="chat",
        ))
        item = (await store.claim_cognee_sync_batch(10))[0]
        await store.complete_cognee_sync(
            item["queue_id"], normal_id,
            dataset_name="anelf_global", dataset_id="d", data_id="dd",
            content_hash="x",
        )
        db = await store._get_db()
        async with store._tx(db):
            await db.execute(
                "UPDATE memories SET source='goal' WHERE id=?", (normal_id,),
            )
        entry = await store.get(normal_id)
        assert entry is not None
        entry.content = "updated goal"
        await store.update(entry)
        batch = await store.claim_cognee_sync_batch(10)
        assert len(batch) == 1
        assert batch[0]["operation"] == "delete"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_dedup_noop_update_skips_write_and_projection(tmp_path) -> None:
    """合并内容与标签均无变化：不落库（version/审计不动）、不触发投影。"""
    from agent.memory.dedup import apply_update

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    store.set_cognee_projection_enabled(True)
    try:
        memory_id = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="原内容", tags=["user:1"],
        ))
        await store.claim_cognee_sync_batch(10)

        result = await apply_update(store, memory_id, "原内容", extra_tags=["user:1"])

        entry = await store.get(memory_id)
        assert result is not None
        assert entry is not None
        assert entry.version == 1
        assert await store.claim_cognee_sync_batch(10) == []
    finally:
        await store.close()


# ==================================================================
# 写盘熔断
# ==================================================================

def test_write_breaker_trips_on_burst() -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    base_ns = 1_000_000_000
    writes = iter([0, 300 * 1024 * 1024])
    times = iter([base_ns, base_ns + 10_000_000_000])
    breaker = WriteBreaker(
        100.0, 60.0, sampler=lambda: next(writes), clock=lambda: next(times),
    )

    breaker.observe()
    breaker.observe()

    tripped, rate_mb_s = breaker.over_threshold()
    assert tripped  # 300MB/10s = 30MB/s > 100MB/60s
    assert rate_mb_s > 100.0 / 60.0


def test_write_breaker_allows_normal_rate() -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    base_ns = 1_000_000_000
    writes = iter([0, 10 * 1024 * 1024])
    times = iter([base_ns, base_ns + 10_000_000_000])
    breaker = WriteBreaker(
        100.0, 60.0, sampler=lambda: next(writes), clock=lambda: next(times),
    )

    breaker.observe()
    breaker.observe()

    tripped, _ = breaker.over_threshold()
    assert not tripped  # 1MB/s < 100MB/60s ≈ 1.67MB/s


def test_write_breaker_unavailable_sampler_disables() -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    def _boom() -> int:
        raise OSError("io_counters unavailable")

    breaker = WriteBreaker(100.0, 60.0, sampler=_boom, clock=lambda: 0)

    breaker.observe()

    assert not breaker.available
    assert breaker.over_threshold() == (False, 0.0)


def test_write_breaker_window_evicts_stale_samples() -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    second = 1_000_000_000
    writes = iter([0, 10 * 1024 ** 3, 10 * 1024 ** 3 + 1024 ** 2])
    times = iter([0, 50 * second, 70 * second])
    breaker = WriteBreaker(
        100.0, 60.0, sampler=lambda: next(writes), clock=lambda: next(times),
    )

    breaker.observe()
    breaker.observe()
    breaker.observe()

    # 从窗口起点算是风暴（10GB/70s），窗口内只剩 1MB/20s → 不熔断
    tripped, _ = breaker.over_threshold()
    assert not tripped


@pytest.mark.asyncio
async def test_projection_allowed_pauses_on_write_storm(tmp_path) -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(
        store,
        client,
        CogneeConfig(
            enabled=True, sync_enabled=True,
            write_breaker_threshold_mb=100.0, write_breaker_window_seconds=60.0,
        ),
    )
    second = 1_000_000_000
    writes = iter([0, 10 * 1024 ** 3])
    times = iter([second, 11 * second])
    coordinator._breaker = WriteBreaker(
        100.0, 60.0, sampler=lambda: next(writes), clock=lambda: next(times),
    )
    try:
        assert coordinator._projection_allowed() is True  # 首个样本不足以判定
        assert coordinator._projection_allowed() is False  # 10GB/10s → 熔断暂停

        status = await coordinator.status()
        assert status.paused
        assert status.paused_until > 0
        assert "超阈值" in status.pause_reason
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_projection_allowed_ignores_disabled_breaker(tmp_path) -> None:
    from agent.memory.cognee.write_breaker import WriteBreaker

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(
        store,
        client,
        CogneeConfig(
            enabled=True, sync_enabled=True, write_breaker_enabled=False,
            write_breaker_threshold_mb=100.0, write_breaker_window_seconds=60.0,
        ),
    )
    second = 1_000_000_000
    writes = iter([0, 10 * 1024 ** 3])
    times = iter([second, 11 * second])
    coordinator._breaker = WriteBreaker(
        100.0, 60.0, sampler=lambda: next(writes), clock=lambda: next(times),
    )
    try:
        assert coordinator._projection_allowed() is True
        assert coordinator._projection_allowed() is True

        status = await coordinator.status()
        assert not status.paused
    finally:
        await store.close()


# ==================================================================
# RRF 融合与数据集作用域
# ==================================================================

def test_datasets_do_not_partition_by_first_tag_or_scope() -> None:
    config = CogneeConfig(dataset_prefix="test")
    assert datasets_for_projection(config) == ["test_global", "test_relations"]
    assert datasets_for_projection(config, "next") == ["next_global", "next_relations"]


def test_rrf_deduplicates_projected_native_memory() -> None:
    config = CogneeConfig(native_weight=1.0, cognee_weight=0.8)
    native = [
        MemorySearchResult(
            id="mem:7",
            snippet="The user prefers concise answers.",
            score=0.7,
            source="memory",
        ),
    ]
    projected = [
        MemorySearchResult(
            id="cognee:chunk",
            snippet="The user prefers concise answers.",
            provenance={"anelf_memory_id": 7},
            score=0.95,
            source="cognee_chunk",
        ),
    ]

    results = reciprocal_rank_fusion(native, projected, config=config, limit=5)

    assert len(results) == 1
    assert results[0].source == "memory"
    assert results[0].score == 1.0


# ==================================================================
# LanceDB 物理压缩
# ==================================================================

def test_compact_lance_tree_reclaims_history_versions(tmp_path, monkeypatch) -> None:
    """真实 lancedb：多次写入制造历史版本，压缩后仅保留最新版本且数据完好。"""
    lancedb = pytest.importorskip("lancedb")
    from agent.memory.cognee.storage import compact_lance_tree

    db_dir = tmp_path / "system" / "databases" / "user" / "ds.lance.db"
    db_dir.mkdir(parents=True)
    connection = lancedb.connect(str(db_dir))
    table = connection.create_table(
        "DocumentChunk_text",
        [{"id": i, "vector": [float(i)] * 8, "text": f"doc{i}"} for i in range(10)],
    )
    for extra in range(5):
        table.add([{"id": 100 + extra, "vector": [0.0] * 8, "text": f"extra{extra}"}])
    table.delete("id < 5")

    versions_dir = db_dir / "DocumentChunk_text.lance" / "_versions"
    assert len(list(versions_dir.iterdir())) > 2

    def forbidden_scan(_root):
        pytest.fail("维护写入窗口不得为展示统计遍历完整索引和恢复点")

    monkeypatch.setattr("agent.memory.cognee.storage.compute_storage_stats", forbidden_scan)

    result = compact_lance_tree(tmp_path / "system" / "databases", 0.0)

    assert result["databases"] == 1
    assert result["tables"] == 1
    assert result["errors"] == []
    assert result["bytes_reclaimed"] > 0
    assert len(list(versions_dir.iterdir())) <= 2
    reopened = lancedb.connect(str(db_dir)).open_table("DocumentChunk_text")
    assert reopened.count_rows() == 10


def test_compact_lance_tree_missing_root_is_noop(tmp_path) -> None:
    pytest.importorskip("lancedb")
    from agent.memory.cognee.storage import compact_lance_tree

    result = compact_lance_tree(tmp_path / "nonexistent", 7.0)

    assert result["databases"] == 0
    assert result["tables"] == 0
    assert result["errors"] == []


def test_compaction_preserves_retained_versions_and_rotates_shared_budget(tmp_path, monkeypatch) -> None:
    lancedb = pytest.importorskip("lancedb")
    import cognee_db_workers.lancedb_compaction as compaction

    from agent.memory.cognee.storage import compact_lance_tree

    db_dir = tmp_path / "system" / "databases" / "probe.lance.db"
    connection = lancedb.connect(str(db_dir))
    versions: dict[str, set[int]] = {}
    for name in ("first", "second"):
        table = connection.create_table(name, [{"id": 0, "vector": [0.0] * 4}])
        for value in range(1, 5):
            table.add([{"id": value, "vector": [float(value)] * 4}])
        versions[name] = {row["version"] for row in table.list_versions()}

    monkeypatch.setattr(compaction, "DEFAULT_MAX_TASKS_PER_RUN", 1)
    retained = compact_lance_tree(db_dir.parent, 1.0, max_versions=2)
    assert retained["errors"] == []
    assert retained["executed_tasks"] == 1
    assert retained["old_versions_removed"] == 0
    for name in versions:
        table = connection.open_table(name)
        assert versions[name] <= {row["version"] for row in table.list_versions()}
        assert table.count_rows() == 5
    assert len(connection.open_table("first").to_lance().get_fragments()) == 1
    assert len(connection.open_table("second").to_lance().get_fragments()) == 5

    rotated = compact_lance_tree(db_dir.parent, 0.0, rotation=1, max_versions=2)
    assert rotated["errors"] == []
    assert rotated["executed_tasks"] == 1
    assert rotated["old_versions_removed"] == 2
    assert rotated["budget_exhausted"] is True
    assert len(connection.open_table("second").to_lance().get_fragments()) == 1
    assert connection.open_table("second").count_rows() == 5


async def test_compaction_cancel_drains_native_write_before_unlocking(store, tmp_path, monkeypatch) -> None:
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def compact(*args: Any, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["max_versions"] == 5000
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("test did not release native writer")
        return {}

    monkeypatch.setattr("agent.memory.cognee.storage.compact_lance_tree", compact)
    config = CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False, compact_max_versions_per_run=5000)
    client = CogneeClient(config)
    client._configured = True
    coordinator = CogneeCoordinator(store, client, config)
    task = asyncio.create_task(coordinator._run_compact())
    try:
        await asyncio.wait_for(started.wait(), 3)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert coordinator._projection_lock.locked()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not coordinator._projection_lock.locked()
    assert client._compact_rotation == 1


async def test_upstream_compaction_is_owned_by_host(tmp_path, monkeypatch) -> None:
    from cognee.infrastructure.databases.vector.lancedb.LanceDBAdapter import LanceDBAdapter

    from agent.memory.cognee.adapters import _host_compaction_reason

    monkeypatch.setattr(LanceDBAdapter, "_compaction_skip_reason", _host_compaction_reason)
    adapter = LanceDBAdapter(str(tmp_path), None, Mock())
    assert await adapter.compact() == {"skipped": "host_managed"}
    assert adapter.connection is None


@pytest.mark.parametrize("operation", ["improve", "idle_inline", "idle_queued"])
async def test_manual_maintenance_cannot_overlap_projection(store, operation) -> None:
    client = _FakeCogneeClient()
    client.improve = AsyncMock(return_value={"stages": [{"stage": "global_context_index", "status": "completed"}]})
    coordinator = CogneeCoordinator(store, client, CogneeConfig(write_breaker_enabled=False))

    async def offer_window():
        await coordinator._wake.wait()
        await coordinator._open_idle_window()

    if operation == "idle_queued":
        coordinator._task = asyncio.create_task(offer_window())
    async with coordinator._projection_lock:
        if operation == "improve":
            task = asyncio.create_task(coordinator.improve("anelf_global"))
        else:
            task = asyncio.create_task(coordinator.run_in_idle_window(client.improve()))
        await asyncio.sleep(0)
        assert not task.done()
        client.improve.assert_not_awaited()
    await task
    if coordinator._task:
        await coordinator._task
    client.improve.assert_awaited_once()


async def test_cancelled_snapshot_releases_worker_even_if_index_is_unavailable(store):
    client = _FakeCogneeClient()
    client.initialize = AsyncMock(side_effect=OSError("index unavailable"))
    coordinator = CogneeCoordinator(store, client, CogneeConfig(sync_interval_seconds=60))
    coordinator._task = asyncio.create_task(coordinator._worker())
    entered = asyncio.Event()

    async def long_snapshot():
        assert coordinator._projection_lock.locked()
        entered.set()
        await asyncio.Event().wait()

    waiter = asyncio.create_task(coordinator.run_in_idle_window(long_snapshot()))
    try:
        async with asyncio.timeout(3):
            await entered.wait()
            with pytest.raises(RuntimeError, match="排队"):
                await coordinator.run_in_idle_window(asyncio.sleep(0))
            calls = client.initialize.await_count
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert await coordinator.run_in_idle_window(asyncio.sleep(0, result="next")) == "next"
            assert client.initialize.await_count > calls
            assert coordinator.is_running
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await coordinator.close()


async def test_queued_snapshot_runs_after_sync_is_disabled(store):
    client = _FakeCogneeClient()
    client.reconfigure = Mock()
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    coordinator._task = asyncio.create_task(asyncio.Event().wait())
    snapshot = AsyncMock(return_value="backup")
    waiter = asyncio.create_task(coordinator.run_in_idle_window(snapshot()))
    try:
        async with asyncio.timeout(2):
            await coordinator._wake.wait()
            snapshot.assert_not_awaited()
            await coordinator._apply_configuration(CogneeConfig(enabled=False))
            assert await waiter == "backup"
            snapshot.assert_awaited_once()
    finally:
        await coordinator.close()


@pytest.mark.parametrize("ready,dataset", [(False, "anelf_global"), (True, "anelf_old_global")])
async def test_manual_enhancement_rechecks_generation_after_lock(store, ready, dataset):
    client = _FakeCogneeClient()
    client.improve = AsyncMock()
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    async with coordinator._projection_lock:
        task = asyncio.create_task(coordinator.improve(dataset))
        await asyncio.sleep(0)
        assert not task.done()
        client.projection_ready = ready
    with pytest.raises(ValueError, match="当前代际"):
        await task
    client.improve.assert_not_awaited()


def test_storage_stats_classifies_components(tmp_path) -> None:
    """存储统计按 向量/图/元数据/原始文档 正确归类，总口径为整个数据目录。"""
    from agent.memory.cognee.storage import compute_storage_stats

    def put(rel: str, size: int) -> None:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    put("data/dataset-1/doc.txt", 10)
    put("system/databases/cognee_db", 100)
    dataset_id = "dd069c9e-3361-5b30-adc2-40e9607aba11"
    put(f"system/databases/user/{dataset_id}.lance.db/T.lance/_versions/1.manifest", 1000)
    put(f"system/databases/user/{dataset_id}.lbug", 500)
    put(f"system/databases/user/{dataset_id}.lbug.wal", 50)
    put("system/databases/user/misc.lock", 5)
    put("system/logs/cognee.log", 7)
    put(".publication/committed/system/graph.lbug", 400)

    stats = compute_storage_stats(tmp_path)

    assert stats["data_bytes"] == 10
    assert stats["metadata_bytes"] == 100
    assert stats["lance_bytes"] == 1000
    assert stats["graph_bytes"] == 550
    assert stats["other_bytes"] == 12
    assert stats["total_bytes"] == 2072
    assert stats["protection_bytes"] == 400
    assert stats["datasets"] == {dataset_id: {"total_bytes": 1550, "graph_bytes": 550, "lance_bytes": 1000}}
    assert stats["computed_at"] > 0
    from agent.memory.cognee.storage import StorageStatsTracker
    tracker = StorageStatsTracker()
    tracker._save_snapshot(str(tmp_path), stats)
    assert tracker._load_snapshot(str(tmp_path)) == stats


@pytest.mark.asyncio
async def test_storage_stats_never_blocks_on_cold_cache(tmp_path) -> None:
    """首次调用立即返回空统计并后台刷新；刷新完成后返回真实值并落快照。"""
    import asyncio

    from agent.memory.cognee.storage import StorageStatsTracker

    tracker = StorageStatsTracker()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "doc.bin").write_bytes(b"x" * 100)

    first = await tracker.get(str(tmp_path))
    assert first["total_bytes"] == 0  # 冷缓存不等待遍历

    await asyncio.wait_for(asyncio.gather(*tracker._tasks), timeout=5)
    assert (await tracker.get(str(tmp_path)))["total_bytes"] == 100
    assert (tmp_path / "storage_stats.json").exists()


@pytest.mark.asyncio
async def test_storage_stats_snapshot_restores_after_restart(tmp_path) -> None:
    """磁盘快照模拟重启恢复：清内存后立即返回上次真实值而非 0；定向失效连快照一起删。"""
    import asyncio
    import json as jsonlib

    from agent.memory.cognee.storage import StorageStatsTracker

    snapshot = {
        "computed_at": 1.0,
        "stats": {
            "total_bytes": 500, "data_bytes": 100, "lance_bytes": 300,
            "graph_bytes": 50, "metadata_bytes": 40, "other_bytes": 10,
        },
    }
    (tmp_path / "storage_stats.json").write_text(jsonlib.dumps(snapshot))

    tracker = StorageStatsTracker()
    stats = await tracker.get(str(tmp_path))
    assert stats["total_bytes"] == 500  # 来自快照而非重新遍历

    # 后台刷新完成后会用真实遍历值覆盖快照
    await asyncio.wait_for(asyncio.gather(*tracker._tasks), timeout=5)
    assert (await tracker.get(str(tmp_path)))["total_bytes"] != 500

    tracker.invalidate(str(tmp_path))
    assert not (tmp_path / "storage_stats.json").exists()
    assert (await tracker.get(str(tmp_path)))["total_bytes"] == 0
    await asyncio.wait_for(asyncio.gather(*tracker._tasks), timeout=5)


@pytest.mark.asyncio
async def test_storage_stats_invalidation_discards_inflight_refresh(
    tmp_path, monkeypatch,
) -> None:
    """数据清理时失效统计，不能让在途旧遍历重新发布已删除的数据占用。"""
    import asyncio
    import threading

    from agent.memory.cognee import storage

    gate = threading.Event()
    started = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_compute(_root):
        loop.call_soon_threadsafe(started.set)
        gate.wait(10)
        return storage.StorageStatsDict(
            total_bytes=100, data_bytes=0, lance_bytes=100,
            graph_bytes=0, metadata_bytes=0, other_bytes=0,
        )

    monkeypatch.setattr(storage, "compute_storage_stats", slow_compute)
    tracker = storage.StorageStatsTracker(ttl_seconds=0.0)
    root = str(tmp_path)

    tracker.schedule_refresh(root)
    await asyncio.wait_for(started.wait(), timeout=5)
    tracker.invalidate(root)
    gate.set()
    await asyncio.wait_for(asyncio.gather(*tracker._tasks), timeout=5)

    assert root not in tracker._cache
    assert not (tmp_path / "storage_stats.json").exists()


class _CompactFakeClient(FakeIndexTransactions):
    def __init__(self) -> None:
        self.compact_calls: list[float] = []
        self.cleanup_modes: list[bool] = []

    async def compact_vector_storage(self, retention_days: float, *, prune_only: bool = False) -> dict:
        self.compact_calls.append(retention_days)
        self.cleanup_modes.append(prune_only)
        return {
            "databases": 1,
            "tables": 2,
            "tables_visited": 2,
            "tables_total": 2,
            "bytes_reclaimed": 600,
            "errors": [],
        }


@pytest.mark.parametrize("mode", ["automatic", "cleanup", "compact", "disabled"])
async def test_cleanup_continuations_publish_progress_and_yield_between_rounds(store, tmp_path, monkeypatch, mode):
    client = _CompactFakeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(
        data_root=str(tmp_path), write_breaker_enabled=False))
    events: list[bool | str] = []
    started = asyncio.Event()
    original = client.compact_vector_storage

    async def clean(retention: float, *, prune_only: bool = False) -> dict[str, Any]:
        assert coordinator._projection_lock.locked()
        events.append(prune_only)
        started.set()
        await asyncio.sleep(0)
        result = await original(retention, prune_only=prune_only)
        return {**result, "old_versions_removed": 3, "next_rotation": len(client.compact_calls),
                "budget_exhausted": len(client.compact_calls) < 3}

    async def projection() -> None:
        await started.wait()
        async with coordinator._projection_lock:
            events.append("projection")
            progress = coordinator._maintenance_status
            assert progress.rounds_completed == 1 and progress.old_versions_removed == 3
            assert progress.bytes_reclaimed == 600
            if mode == "disabled":
                coordinator.config.enabled = False

    monkeypatch.setattr(client, "compact_vector_storage", clean)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", lambda _: None)
    other = asyncio.create_task(projection())
    async with coordinator._projection_lock:
        if mode == "automatic":
            await asyncio.wait_for(coordinator._maybe_compact(busy=True), 1)
        else:
            await coordinator.request_compact(prune_only=mode in {"cleanup", "disabled"})
        assert not started.is_set()
    result, _ = await asyncio.wait_for(asyncio.gather(coordinator._maintenance_task, other), 5)
    if mode == "disabled":
        assert events == [True, "projection"] and result["rounds"] == 1
        assert coordinator._cleanup_pressure.pending and not coordinator._cleanup_pressure.failed
        return
    assert events == [mode != "compact", "projection", True, True]
    assert result["rounds"] == 3 and result["old_versions_removed"] == 9
    assert result["bytes_reclaimed"] == 1800 and not result["budget_exhausted"]
    assert coordinator._maintenance_status is None
    assert "已完成 3 轮" in coordinator.last_compact_summary


@pytest.mark.parametrize("stop", ["budget", "single", "failure", "table_error", "no_progress"])
async def test_cleanup_continuations_stop_at_budget_error_or_no_progress(store, tmp_path, monkeypatch, stop):
    clock_ns = 1_000_000_000
    monkeypatch.setattr("agent.memory.cognee.coordinator.time.monotonic_ns", lambda: clock_ns)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", lambda _: None)
    client = _CompactFakeClient()
    calls = 0

    async def clean(retention: float, *, prune_only: bool = False) -> dict[str, Any]:
        nonlocal clock_ns, calls
        calls += 1
        clock_ns += 7_000_000_000
        if stop == "failure" and calls == 2:
            raise RuntimeError("next round failed; previous recovery point retained")
        return {"databases": 1, "tables": 1, "bytes_reclaimed": 0,
                "tables_visited": 1, "tables_total": 1,
                "errors": ["table cleanup failed"] if stop == "table_error" else [],
                "old_versions_removed": 0 if stop == "no_progress" else 2,
                "next_rotation": 0, "budget_exhausted": True}

    monkeypatch.setattr(client, "compact_vector_storage", clean)
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path),
        write_breaker_enabled=False,
        compact_cleanup_budget_seconds=0 if stop == "single" else 10 if stop == "budget" else 120))
    await coordinator.request_compact(prune_only=True)
    result = await coordinator._maintenance_task
    assert calls == (1 if stop in {"single", "table_error", "no_progress"} else 2)
    assert result["rounds"] == (1 if stop in {"single", "failure", "table_error", "no_progress"} else 2)
    assert result["old_versions_removed"] == (0 if stop == "no_progress" else result["rounds"] * 2)
    assert bool(result.get("error")) is (stop == "failure")
    assert coordinator._maintenance_cost_ns == calls * 7_000_000_000
    assert coordinator._maintenance_status is None
    if stop == "failure":
        assert "已完成 1 轮" in coordinator.last_compact_summary


@pytest.mark.parametrize("signal", ["versions", "growth", "none", "unknown", "disabled", "cooldown", "slow", "timer", "failed", "off"])
async def test_growth_cleanup_triggers_early_with_cooldown_and_time_fallback(store, tmp_path, monkeypatch, signal):
    from agent.memory.cognee.cleanup_policy import VersionFootprint

    base = 1_000_000_000
    clock_ns = base + 120_000_000_000
    monkeypatch.setattr("agent.memory.cognee.coordinator.time.monotonic_ns", lambda: clock_ns)
    tracker = "agent.memory.cognee.coordinator.cognee_storage_stats"
    read_stats = AsyncMock(side_effect=AssertionError("trigger must not scan data files"))
    monkeypatch.setattr(tracker + ".get", read_stats)
    monkeypatch.setattr(tracker + ".schedule_refresh", lambda _: None)
    client = _CompactFakeClient()
    client.publication_status = {"lance_version_files": 15, "lance_bytes": 100}
    config = CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False,
        compact_cleanup_interval_seconds=3600, compact_cleanup_version_threshold=5, compact_cleanup_growth_mb=1)
    coordinator = CogneeCoordinator(store, client, config)
    coordinator._last_cleanup_ns = coordinator._last_compact_ns = base
    coordinator._cleanup_pressure.finish(VersionFootprint(10, 100), pending=False, failed=signal == "failed")
    if signal in {"none", "growth"}:
        client.publication_status["lance_version_files"] = 14
    if signal == "growth":
        client.publication_status["lance_bytes"] += 1024**2
    if signal in {"unknown", "timer"}:
        client.publication_status = {}
    if signal == "disabled":
        config.compact_cleanup_version_threshold = config.compact_cleanup_growth_mb = 0
    if signal == "off":
        config.compact_enabled = False
    if signal == "cooldown":
        clock_ns = base + 59_000_000_000
    if signal == "slow":
        coordinator._maintenance_cost_ns = 100_000_000_000
    if signal == "timer":
        clock_ns = base + 3_600_000_000_000
    if signal in {"versions", "growth"}:
        coordinator._last_compact_ns = None  # 增长压力优先清理，不在同一时机安排碎片重写。
    expected = signal in {"versions", "growth", "timer"}
    async with coordinator._projection_lock:
        await asyncio.wait_for(coordinator._maybe_compact(), 1)
        task = coordinator._maintenance_task
        await coordinator._maybe_compact()
        assert (task is not None) is expected
        assert coordinator._maintenance_task is task and not client.compact_calls
    if expected:
        await task
    assert client.cleanup_modes == ([True] if expected else [])
    read_stats.assert_not_awaited()
    if signal == "failed":
        clock_ns = base + 3_600_000_000_000
        await coordinator._maybe_compact()
        await coordinator._maintenance_task
        assert not coordinator._cleanup_pressure.failed and client.cleanup_modes == [True]


async def test_pressure_continuation_covers_unvisited_tables_across_budgets_without_empty_loops(store, tmp_path, monkeypatch):
    clock_ns = 1_000_000_000
    monkeypatch.setattr("agent.memory.cognee.coordinator.time.monotonic_ns", lambda: clock_ns)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", lambda _: None)
    client = _CompactFakeClient()
    client.publication_status = {"lance_version_files": 100, "lance_bytes": 100}
    original = client.compact_vector_storage

    async def scan(retention: float, *, prune_only: bool = False) -> dict[str, Any]:
        result = await original(retention, prune_only=prune_only)
        return {**result, "old_versions_removed": 0, "tables_visited": 8,
                "tables_total": 26, "next_rotation": len(client.compact_calls) * 8 % 26, "budget_exhausted": True}

    monkeypatch.setattr(client, "compact_vector_storage", scan)
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path),
        write_breaker_enabled=False, compact_cleanup_interval_seconds=3600, compact_cleanup_budget_seconds=0))
    coordinator._last_compact_ns = clock_ns
    await coordinator.request_compact(prune_only=True)
    await coordinator._maintenance_task
    for _ in range(3):
        assert coordinator._cleanup_pressure.pending
        clock_ns += 60_000_000_000
        await coordinator._maybe_compact(busy=True)
        await coordinator._maintenance_task
    assert len(client.compact_calls) == 4 and not coordinator._cleanup_pressure.pending
    clock_ns += 60_000_000_000
    await coordinator._maybe_compact(busy=True)
    assert len(client.compact_calls) == 4


@pytest.mark.parametrize("clock_ns", [1_000_000_000, 172_800_000_000_000])
async def test_cleanup_has_its_own_interval_and_does_not_rewrite_fragments(store, tmp_path, monkeypatch, clock_ns):
    monkeypatch.setattr("agent.memory.cognee.coordinator.time.monotonic_ns", lambda: clock_ns)
    client = _CompactFakeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False))
    await coordinator._maybe_compact()
    await coordinator._maintenance_task
    assert client.cleanup_modes == [False]
    clock_ns += int(coordinator.config.compact_cleanup_interval_seconds * 1e9)
    await coordinator._maybe_compact()
    await coordinator._maintenance_task
    assert client.cleanup_modes == [False, True]
    await coordinator._maybe_compact()
    assert client.cleanup_modes == [False, True]
    await coordinator.request_compact()
    await coordinator._maintenance_task
    assert client.cleanup_modes == [False, True, False]


async def test_nonempty_queue_still_yields_to_maintenance_between_batches(store, tmp_path, monkeypatch):
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False))
    events = []
    monkeypatch.setattr(coordinator.rebuild, "advance", AsyncMock())
    monkeypatch.setattr(store, "claim_cognee_sync_batch", AsyncMock(return_value=[{"queue_id": 1}]))

    async def process(batch):
        assert coordinator._projection_lock.locked()
        events.append("batch")

    async def maintain(*, busy):
        assert busy
        assert not coordinator._projection_lock.locked()
        events.append("maintenance")
        coordinator._closing = True

    monkeypatch.setattr(coordinator, "_process_entries", process)
    monkeypatch.setattr(coordinator, "_maybe_compact", maintain)
    await asyncio.wait_for(coordinator._worker(), 2)
    assert events == ["batch", "maintenance"]


async def test_manual_cleanup_returns_while_batch_busy_and_deduplicates_requests(store, tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    client = _CompactFakeClient()
    compact = client.compact_vector_storage

    async def maintain(*args, **kwargs):
        entered.set()
        await release.wait()
        return await compact(*args, **kwargs)

    monkeypatch.setattr(client, "compact_vector_storage", maintain)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", lambda _: None)
    coordinator = CogneeCoordinator(store, client, CogneeConfig(
        data_root=str(tmp_path), sync_enabled=False, write_breaker_enabled=False))
    try:
        async with coordinator._projection_lock:
            response = await asyncio.wait_for(coordinator.request_compact(prune_only=True), 2)
            assert response == {"ok": True, "scheduled": True}
            task = coordinator._maintenance_task
            assert coordinator._maintenance_status.mode == "cleanup"
            assert coordinator._maintenance_status.phase == "queued"
            assert coordinator._maintenance_status.rounds_completed == 0
            assert (await coordinator.request_compact(prune_only=True))["ok"]
            assert not (await coordinator.request_compact())["ok"]
            await coordinator._maybe_compact()
            assert coordinator._maintenance_task is task and not entered.is_set()
        await asyncio.wait_for(entered.wait(), 2)
        assert coordinator._maintenance_status.phase == "running"
        memory_id = await asyncio.wait_for(store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="saved during cleanup")), 5)
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(coordinator._maintenance_task, 5)
    assert client.cleanup_modes == [True]
    assert coordinator._maintenance_status is None
    assert (await store.get(memory_id)).content == "saved during cleanup"


@pytest.mark.parametrize("running", [False, True])
async def test_shutdown_cancels_owned_maintenance_without_starting_another_write(store, tmp_path, monkeypatch, running):
    client = _CompactFakeClient()
    entered = asyncio.Event()

    async def maintain(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "compact_vector_storage", maintain)
    monkeypatch.setattr(client, "quiesce", Mock(), raising=False)
    monkeypatch.setattr(client, "close", AsyncMock(), raising=False)
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False))
    await coordinator._projection_lock.acquire()
    try:
        await coordinator.request_compact(prune_only=True)
        task = coordinator._maintenance_task
        if running:
            coordinator._projection_lock.release()
            await asyncio.wait_for(entered.wait(), 2)
        coordinator.quiesce()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert entered.is_set() is running
        with pytest.raises(RuntimeError, match="关停"):
            await coordinator.request_compact()
    finally:
        if coordinator._projection_lock.locked():
            coordinator._projection_lock.release()
        await asyncio.wait_for(coordinator.close(), 5)
    assert coordinator._maintenance_task is None and coordinator._maintenance_status is None


async def test_slow_maintenance_yields_to_sync_and_defers_fragment_rewrites(store, tmp_path, monkeypatch):
    clock_ns = 1_000_000_000
    monkeypatch.setattr("agent.memory.cognee.coordinator.time.monotonic_ns", lambda: clock_ns)
    monkeypatch.setattr("agent.memory.cognee.coordinator.cognee_storage_stats.schedule_refresh", lambda _: None)

    class SlowMaintenance(_CompactFakeClient):
        async def compact_vector_storage(self, *args, **kwargs):
            nonlocal clock_ns
            clock_ns += 200_000_000_000
            return await super().compact_vector_storage(*args, **kwargs)

    client = SlowMaintenance()
    coordinator = CogneeCoordinator(store, client, CogneeConfig(data_root=str(tmp_path), write_breaker_enabled=False))
    await coordinator._maybe_compact(busy=True)
    await coordinator._maintenance_task
    assert client.cleanup_modes == [True]  # 繁忙时不自动合并碎片。
    clock_ns += 600_000_000_000
    await coordinator._maybe_compact(busy=True)
    assert client.cleanup_modes == [True]  # 配置周期已到，实际维护成本要求继续让出同步。
    clock_ns += 1_200_000_000_000
    await coordinator._maybe_compact(busy=True)
    await coordinator._maintenance_task
    assert client.cleanup_modes == [True, True]
    await coordinator._maybe_compact()
    assert client.cleanup_modes == [True, True]  # 碎片合并也不能绕过刚结束维护的冷却。
    clock_ns += 1_800_000_000_000
    await coordinator._maybe_compact()
    await coordinator._maintenance_task
    assert client.cleanup_modes == [True, True, False]  # 空闲时完成到期的碎片合并。
    await coordinator.request_compact()
    await coordinator._maintenance_task
    assert client.cleanup_modes == [True, True, False, False]  # 显式请求不受自动冷却拦截。


@pytest.mark.parametrize("max_versions", [1, 2, 5])
def test_version_only_maintenance_rotates_budget_and_preserves_latest_rows(tmp_path, monkeypatch, max_versions):
    lancedb = pytest.importorskip("lancedb")
    import agent.memory.cognee.storage as storage

    monkeypatch.setattr(storage, "_MAINTENANCE_TABLE_BUDGET", 1)
    db_dir = tmp_path / "system/databases/test.lance.db"
    conn = lancedb.connect(str(db_dir))
    for name in ("a", "b"):
        table = conn.create_table(name, [{"id": 0, "vector": [0.0, 1.0]}])
        for i in range(1, 5):
            table.add([{"id": i, "vector": [float(i), 1.0]}])
    rotation = 0
    removed = 0
    for _ in range(2 * ((4 + max_versions - 1) // max_versions)):
        result = storage.compact_lance_tree(db_dir.parent, 0, rotation=rotation, prune_only=True,
                                          max_versions=max_versions)
        rotation = result["next_rotation"]
        assert 0 < result["old_versions_removed"] <= max_versions
        removed += result["old_versions_removed"]
        assert result["executed_tasks"] == 0
        assert not result["errors"]
    assert removed == 8
    for name in ("a", "b"):
        table = conn.open_table(name)
        assert table.count_rows() == 5
        assert len(table.list_versions()) == 1
        assert len(table.to_lance().get_fragments()) == 5


@pytest.mark.asyncio
async def test_coordinator_compact_idle_scheduling(tmp_path) -> None:
    """空闲窗口按间隔自动压缩；关闭自动维护不影响显式请求。"""
    import asyncio

    store = MemoryStore(str(tmp_path / "memory.sqlite3"))
    client = _CompactFakeClient()
    coordinator = CogneeCoordinator(
        store,
        client,
        CogneeConfig(
            enabled=True,
            data_root=str(tmp_path / "cognee"),
            compact_interval_seconds=3600.0,
            compact_retention_days=3.0,
            write_breaker_enabled=False,
        ),
    )
    try:
        coordinator._last_cleanup_ns = coordinator._last_compact_ns = time.monotonic_ns()  # 间隔未到期
        await coordinator._maybe_compact()
        assert client.compact_calls == []

        await coordinator.request_compact()  # 同步暂停时也立即返回，由后台任务执行。
        await coordinator._maintenance_task
        assert client.compact_calls == [3.0]
        assert coordinator.last_compact_at > 0
        assert "回收" in coordinator.last_compact_summary

        await coordinator.request_compact()  # 显式请求不受自动冷却限制。
        await coordinator._maintenance_task
        assert client.compact_calls == [3.0, 3.0]

        coordinator.config.compact_enabled = False
        await coordinator._maybe_compact()
        assert client.compact_calls == [3.0, 3.0]
        await coordinator.request_compact()
        await coordinator._maintenance_task
        assert client.compact_calls == [3.0, 3.0, 3.0]
        assert coordinator._maintenance_status is None
        from agent.memory.cognee.storage import cognee_storage_stats

        await asyncio.wait_for(asyncio.gather(*cognee_storage_stats._tasks), timeout=5)
    finally:
        await store.close()


# ==================================================================
# 定向实体检索（node_name 通道）
# ==================================================================

class _TargetingFakeClient:
    projection_ready = True
    projection_namespace = ""
    """定向检索假客户端：记录 recall 调用参数。"""

    def __init__(self):
        self.calls: list[dict] = []

    async def initialize(self):
        return SimpleNamespace(ready=True)

    async def available_datasets(self, names):
        return names

    def search_type(self, name):
        return str(name).upper()

    async def recall(self, query, **kwargs):
        self.calls.append(kwargs)
        return []


@pytest.mark.asyncio
async def test_search_cognee_targeted_lane_uses_node_names() -> None:
    from agent.memory.cognee.fusion import search_cognee

    client = _TargetingFakeClient()
    config = CogneeConfig(enabled=True)
    await search_cognee(
        client, config, "查询", ["anelf_global"], 5,
        ["CHUNKS"], node_names=["阿辰", "老王"],
    )
    targeted = [c for c in client.calls if c.get("node_name")]
    # 定向通道每数据集一次（不随 search_types 翻倍），node_name 透传 cognee
    assert len(targeted) == 1
    assert targeted[0]["node_name"] == sorted(["阿辰", "老王"])
    assert targeted[0]["top_k"] == max(5, 5 * config.recall_pool_multiplier)
    # 常规通道不带 node_name
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_search_cognee_without_node_names_skips_targeted_lane() -> None:
    from agent.memory.cognee.fusion import search_cognee

    client = _TargetingFakeClient()
    await search_cognee(
        client, CogneeConfig(enabled=True), "查询", ["anelf_global"], 5, ["CHUNKS"],
    )
    assert all("node_name" not in c for c in client.calls)


# ==================================================================
# 投影文档解析（fusion 边界：干净正文 + 标签回填）
# ==================================================================

class _ProjectionFakeClient(_TargetingFakeClient):
    """返回原文与结构化归属，验证边界解析。"""

    def __init__(self):
        super().__init__()
        self._items = None

    async def recall(self, query, **kwargs):
        if self._items is None:
            from agent.memory.cognee.types import CogneeRecallItem
            self._items = [
                CogneeRecallItem(
                    id="cognee:1",
                    content="阿辰喜欢火锅",
                    metadata={"anelf_attribution": {"tags": ["user:qq:1", "topic:火锅"]}},
                    score=0.9,
                    source="cognee_chunk",
                    dataset_name="anelf_global",
                ),
            ]
        return self._items


@pytest.mark.asyncio
async def test_search_cognee_parses_projection_and_backfills_tags() -> None:
    from agent.memory.cognee.fusion import search_cognee

    client = _ProjectionFakeClient()
    results = await search_cognee(
        client, CogneeConfig(enabled=True), "查询", ["anelf_global"], 5, ["CHUNKS"],
    )
    assert len(results) == 1
    r = results[0]
    # 正文与管理元数据独立传递，标签回填供归属标注与加权使用。
    assert r.snippet == "阿辰喜欢火锅"
    assert r.tags == ["user:qq:1", "topic:火锅"]


@pytest.mark.parametrize("healthy,retries", [(0, 5), (1, 5), (3, 2)])
async def test_policy_rejection_stops_at_one_source_and_preserves_other_projections(
    store, monkeypatch, healthy, retries,
):
    from agent.memory.cognee.types import CogneePipelineError

    store.set_cognee_projection_enabled(True)
    rejected = await store.add(MemoryEntry(content="first record", memory_type=MemoryType.SEMANTIC))
    others = [await store.add(MemoryEntry(content=f"unrelated record {i}", memory_type=MemoryType.SEMANTIC))
              for i in range(healthy)]
    groups = []
    client = _FakeCogneeClient()
    add = client.add

    async def collect(data, **kwargs):
        groups.append({int(item["external_metadata"]["anelf_memory_id"]) for item in data})
        return await add(data, **kwargs)

    async def extract(**kwargs):
        if rejected in groups[-1]:
            raise CogneePipelineError("worker", "ContentPolicyViolationError", "private request text")

    client.add = collect
    client.cognify = extract
    coordinator = CogneeCoordinator(store, client, CogneeConfig(max_retries=retries))
    now = time.time_ns()
    monkeypatch.setattr("agent.memory.store.cognee_queue.time.time_ns", lambda: now)
    for _ in range(6):
        batch = await store.claim_cognee_sync_batch(10)
        if not batch:
            break
        await coordinator._process_batch(batch)
        now += 600_000_000_000

    assert await store.get_cognee_sync_status() == {"pending": 0, "failed": 1, "synced": healthy}
    assert groups.count({rejected}) == 1
    for other in others:
        assert (await store.get_cognee_mapping(other))["data_id"] == f"data-{other}"
    assert await store.get_cognee_mapping(rejected) is None
    assert (await store.get(rejected)).content == "first record"
    status = await coordinator.status()
    assert "ContentPolicyViolationError" in status.last_error and "private request text" not in status.last_error
    assert await store.retry_failed_cognee_sync() == 1
    client.cognify = AsyncMock()
    await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
    assert (await store.get_cognee_mapping(rejected))["data_id"] == f"data-{rejected}"


async def test_projection_failure_keeps_legacy_data_and_permanent_error_stops_retry(store):
    store.set_cognee_projection_enabled(True)
    entry_id = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="new version"))
    items = await store.claim_cognee_sync_batch(10)
    await store.complete_cognee_sync(items[0]["queue_id"], entry_id, dataset_name="anelf_global",
        dataset_id="dataset-id", data_id="legacy-id", content_hash="old")
    entry = await store.get(entry_id)
    entry.content = "changed version"
    await store.update(entry)
    items = await store.claim_cognee_sync_batch(10)
    client = _FakeCogneeClient()
    client.cognify = AsyncMock(side_effect=ValueError("invalid extraction schema"))
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    await coordinator._process_batch(items)
    assert not client.deleted
    assert (await store.get_cognee_mapping(entry_id))["data_id"] == "legacy-id"
    assert (await store.get_cognee_sync_status())["failed"] == 1
    client.cognify = AsyncMock()
    await store.retry_failed_cognee_sync()
    await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
    assert client.deleted == [("dataset-id", "legacy-id")]
    assert (await store.get_cognee_mapping(entry_id))["data_id"] == f"data-{entry_id}"


async def test_cognify_timeout_keeps_projection_pending_and_retries_same_document(store, monkeypatch):
    from cognee.modules.pipelines.exceptions import CognifyFailedError

    from agent.memory.cognee.errors import error_details

    store.set_cognee_projection_enabled(True)
    entry_id = await store.add(MemoryEntry(content="pending extraction", memory_type=MemoryType.SEMANTIC))
    client = _FakeCogneeClient()
    client.cognify = AsyncMock(side_effect=CognifyFailedError(
        dataset_name="anelf_global", error_class="TimeoutError", error_message=None,
    ))
    assert error_details(client.cognify.side_effect) == ("TimeoutError", "底层未提供错误详情（数据集: anelf_global）")
    warning = Mock()
    monkeypatch.setattr("agent.memory.cognee.writer.log", warning)
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    items = await store.claim_cognee_sync_batch(10)
    await coordinator._process_batch(items)
    assert await store.get_cognee_mapping(entry_id) is None
    assert await store.get_cognee_sync_status() == {"pending": 1, "failed": 0, "synced": 0}
    assert not await store.claim_cognee_sync_batch(10)
    last_error = (await coordinator.status()).last_error
    assert last_error.count("CognifyFailedError:") == 1
    assert "TimeoutError" in last_error
    assert "422" not in last_error
    assert "raise_on_error=False" not in last_error
    assert "stage:cognify" in warning.call_args.args[0]
    assert "queue_id=" in warning.call_args.args[0] and "第 1 次" in warning.call_args.args[0]
    assert "耗时" in warning.call_args.args[0]
    # 重启之后未解决的超时仍来自持久队列，而不是进程内 last_error。
    restarted = CogneeCoordinator(store, client, CogneeConfig())
    recovering = await restarted.status()
    assert recovering.retrying == 1 and recovering.next_retry_at > time.time()
    assert recovering.active is None and "TimeoutError" in recovering.last_error

    retry_time = time.time_ns() + 2_000_000_000
    monkeypatch.setattr("agent.memory.store.cognee_queue.time.time_ns", lambda: retry_time)
    client.cognify = AsyncMock()
    await coordinator._process_batch(await store.claim_cognee_sync_batch(10))
    assert client.items[0]["data_id"] == client.items[1]["data_id"]
    assert await store.get_cognee_sync_status() == {"pending": 0, "failed": 0, "synced": 1}
    assert (await coordinator.status()).last_error == ""


def test_existing_embedding_data_adopts_identity_without_rebuilding(tmp_path):
    from agent.memory.cognee.embedding_identity import validate_embedding

    artifact = tmp_path / "system" / "old-vector-data"
    artifact.parent.mkdir()
    artifact.write_bytes(b"preserve")
    payload = {"embedding_model": "openai/embed", "embedding_provider": "openai",
               "embedding_endpoint": "https://example.invalid/v1", "embedding_dimensions": 1024}
    validate_embedding(tmp_path, payload, record=True)
    validate_embedding(tmp_path, {**payload, "embedding_api_key": "rotated"}, record=True)
    automatic = {**payload, "embedding_dimensions": 0}
    assert validate_embedding(tmp_path, automatic)["embedding_dimensions"] == 1024
    assert automatic["embedding_dimensions"] == 0
    for changes in ({"embedding_model": "other"}, {"embedding_dimensions": 2048}):
        with pytest.raises(CogneeConfigError, match="不兼容"):
            validate_embedding(tmp_path, {**payload, **changes}, record=True)
    assert artifact.read_bytes() == b"preserve"
    assert json.loads((tmp_path / "anelf-embedding.json").read_text())["model"] == "embed"


def test_source_error_survives_pipeline_wrappers_and_worker_transport():
    from cognee.modules.pipelines.exceptions import CognifyFailedError, PipelineRunFailedError

    from agent.memory.cognee.errors import error_details, error_text, retryable
    from agent.memory.cognee.types import CogneePipelineError

    wrapped = PipelineRunFailedError()
    wrapped.first_error = CognifyFailedError(error_class="ContentPolicyViolationError", error_message="private")
    generic = CognifyFailedError(
        error_class="BadRequestError", error_message='{"error":{"code":"cyber_policy","message":"private"}}',
    )
    for error in (wrapped, generic):
        cause, detail = error_details(error)
        received = CogneePipelineError("worker", cause, detail)
        assert not retryable(received) and retryable(received, multiple_sources=True)
        assert cause == "ContentPolicyViolationError" and "private" not in detail
        assert "private" not in error_text(error)
    assert not retryable(CogneePipelineError("worker", "BadRequestError", "unknown parameter"), multiple_sources=True)


def test_embedding_error_classification_survives_sdk_pipeline_and_worker() -> None:
    from cognee.infrastructure.databases.exceptions.exceptions import (
        EmbeddingContextWindowTooSmallError,
        EmbeddingCredentialsError,
        EmbeddingEncodingError,
        EmbeddingException,
    )
    from cognee.modules.pipelines.exceptions import CognifyFailedError

    from agent.memory.cognee.errors import error_details, error_text, issue_reason, retryable
    from agent.memory.cognee.types import CogneePipelineError

    for raw, reason, retry in (
        (EmbeddingException("Embedding request timed out. Check EMBEDDING_ENDPOINT connectivity."), "timeout", True),
        (EmbeddingException("Cannot connect to embedding endpoint. Check EMBEDDING_ENDPOINT."), "other", True),
        (EmbeddingException("Invalid EMBEDDING_ENDPOINT. Please set a valid URL."), "other", False),
        (EmbeddingCredentialsError("denied"), "access", False),
        (EmbeddingEncodingError("unsupported"), "other", False),
        (EmbeddingContextWindowTooSmallError(), "context", False),
    ):
        pipeline = CognifyFailedError(error_class=type(raw).__name__, error_message=str(raw))
        worker = CogneePipelineError("worker", *error_details(pipeline))
        legacy = CogneePipelineError("worker", type(raw).__name__, str(raw))
        for exc in (raw, pipeline, worker, legacy):
            assert issue_reason(error_text(exc)) == reason
            assert retryable(exc) is retry
            assert retryable(exc, multiple_sources=True) is (retry or reason == "context")
    declined = EmbeddingException("provider declined input", status_code=400)
    assert not retryable(declined)
    assert not retryable(CogneePipelineError("worker", *error_details(declined)))


def test_retry_policy_rejects_permanent_nested_failures():
    from agent.memory.cognee.errors import error_details, retryable
    from agent.memory.cognee.types import CogneePipelineError

    wrapped = RuntimeError("pipeline failed")
    wrapped.__cause__ = ValueError("invalid JSON")
    assert not retryable(wrapped)
    assert not retryable(asyncio.CancelledError())
    assert retryable(TimeoutError("temporary"))
    for problem in (ValueError, TypeError, TimeoutError, ConnectionError):
        wrapped.__cause__ = problem("private inner payload")
        outer = RuntimeError("indexing failed")
        outer.__cause__ = wrapped
        received = CogneePipelineError("worker", *error_details(outer))
        assert "private" not in str(received)
        assert received.error_class == problem.__name__
        assert retryable(received) == retryable(outer)


@pytest.mark.parametrize("error_class,expected", [
    ("TimeoutError", True), ("AuthenticationError", False), ("ContentPolicyViolationError", False),
    ("ContentPolicyFilterError", False), ("ContextWindowExceededError", False), ("RateLimitError", True),
])
async def test_pipeline_retry_uses_root_cause_instead_of_wrapper_status(monkeypatch, error_class, expected):
    from agent.memory.cognee.errors import retryable
    from agent.memory.cognee.types import CogneePipelineError

    wrapper = type("CognifyFailedError", (RuntimeError,), {"status_code": 422, "error_class": error_class})
    assert retryable(wrapper("cognify failed")) is expected
    wrapped = type("PipelineRunFailedError", (RuntimeError,), {"status_code": 422})("pipeline failed")
    wrapped.first_error = TimeoutError("network")
    assert retryable(wrapped)

    client = CogneeClient(CogneeConfig())
    monkeypatch.setattr(client, "_call", AsyncMock(return_value=SimpleNamespace(
        status="PipelineRunErrored", error_class=error_class, error_message="root cause",
    )))
    with pytest.raises(CogneePipelineError) as caught:
        await client.add([])
    assert retryable(caught.value) is expected
    assert error_class in str(caught.value)


def test_disabling_cognee_does_not_require_a_valid_embedding(monkeypatch):
    monkeypatch.setattr("agent.memory.cognee.model_config.resolve_embedding_llm_config",
                        Mock(side_effect=AssertionError("disabled configuration does not write vectors")))
    CogneeClient(CogneeConfig()).validate_configuration(CogneeConfig(enabled=False))


async def test_projection_ids_are_stable_and_isolated_by_dataset(monkeypatch, tmp_path):
    client = CogneeClient(CogneeConfig(data_root=str(tmp_path)))
    client._module = SimpleNamespace()
    client._configured = True
    monkeypatch.setattr("agent.memory.cognee.sdk_client.importlib.import_module",
        lambda name: SimpleNamespace(DataItem=lambda data, **kwargs: SimpleNamespace(data=data, **kwargs)))
    async def item(data, dataset):
        return await client.make_data_item(data, label="anelf-memory-1", external_metadata={}, dataset_name=dataset)
    first = await item("old", "global")
    assert first.literal_text is True
    assert (await item("old", "global")).data_id == first.data_id
    assert (await item("new", "global")).data_id != first.data_id
    assert (await item("old", "private")).data_id != first.data_id


async def test_embedding_transport_does_not_change_host_drop_policy():
    from agent.memory.cognee.adapters import _EmbeddingTransport

    module = SimpleNamespace(aembedding=AsyncMock(return_value=[[1.0]]), drop_params=False)
    proxy = _EmbeddingTransport(module)
    assert await proxy.aembedding(model="test", input=["query"]) == [[1.0]]
    assert module.aembedding.call_args.kwargs["drop_params"] is True
    assert module.drop_params is False


async def test_reconfigure_drains_projection_before_switching_config(store, monkeypatch):
    client = _FakeCogneeClient()
    client.reconfigure = Mock()
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    started, release = asyncio.Event(), asyncio.Event()

    async def process(batch):
        started.set()
        await release.wait()

    monkeypatch.setattr(coordinator, "_process_entries", process)
    batch = asyncio.create_task(coordinator._process_batch([]))
    await started.wait()
    await asyncio.wait_for(coordinator.reconfigure(CogneeConfig(enabled=False)), timeout=0.2)
    switch = coordinator._configuration_task
    assert switch is not None
    try:
        await asyncio.sleep(0)
        assert coordinator.configuration_pending
        client.reconfigure.assert_not_called()
        await coordinator.reconfigure(CogneeConfig(enabled=False, dataset_prefix="latest"))
        release.set()
        await asyncio.gather(batch, switch)
        client.reconfigure.assert_called_once()
        assert not coordinator.config.enabled
        assert coordinator.config.dataset_prefix == "latest"
        assert not coordinator.configuration_pending
    finally:
        for task in (batch, switch):
            task.cancel()
        await asyncio.gather(batch, switch, return_exceptions=True)


async def test_close_cancels_pending_configuration(store: MemoryStore) -> None:
    client = _FakeCogneeClient()
    coordinator = CogneeCoordinator(store, client, CogneeConfig())
    async with coordinator._projection_lock:
        await coordinator.reconfigure(CogneeConfig(enabled=False))
        await asyncio.sleep(0)
        closing = asyncio.create_task(coordinator.close())
        await asyncio.sleep(0)
        assert not closing.done()
    await asyncio.wait_for(closing, timeout=0.2)
    assert not coordinator.configuration_pending
    assert coordinator.config.enabled
    assert not client.ready


async def test_configuration_failure_is_visible_and_recoverable(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> None:
    coordinator = CogneeCoordinator(store, _FakeCogneeClient(), CogneeConfig())
    apply = AsyncMock(side_effect=RuntimeError("invalid extraction configuration"))
    monkeypatch.setattr(coordinator, "_apply_configuration", apply)
    await coordinator.reconfigure(CogneeConfig(sync_enabled=False))
    await coordinator._configuration_task
    status = await coordinator.status()
    assert not status.configuration_pending
    assert "invalid extraction configuration" in status.configuration_error
    apply.side_effect = None
    await coordinator.reconfigure(CogneeConfig(sync_enabled=False))
    await coordinator._configuration_task
    assert not (await coordinator.status()).configuration_error


async def test_slow_progress_observation_does_not_delay_status_and_is_owned_until_close():
    from agent.memory.cognee.progress import ProjectionProgress
    monitor = ProjectionProgress()
    entered, cancelled = asyncio.Event(), asyncio.Event()

    async def read(_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with monitor.batch([{}]):
        monitor.stage("cognify", dataset_id="dataset")
        state = await asyncio.wait_for(monitor.snapshot(read), 1)
        assert state.pipeline is None and state.progress_checked_at == 0
        await asyncio.wait_for(entered.wait(), 1)
        task = monitor._read_task
        await asyncio.wait_for(monitor.snapshot(read), 1)
        assert monitor._read_task is task
        await asyncio.wait_for(monitor.close(), 1)
        assert cancelled.is_set() and task.done()
        await monitor.snapshot(read)
        assert monitor._read_task is None
