"""运行时晚绑定施绑点 — bootstrap 组装完成后的唯一接线入口。

端口由各消费模块声明（``core.latebind.LateBinding``），本模块在组合根
位置统一施绑，check_health 经 ``assert_wired()`` 校验无遗漏。
纪律：只分发已创建的引用 —— 不创建资源、不调用业务方法，保证接线
无序可依赖、清单可审计。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from agent.delegation.delegation_manager import DelegationManager
    from agent.hooks_llm import HookRuntime
    from agent.memory.auto_capture import AutoCapturePipeline
    from agent.memory.cognee.client import CogneeClient
    from agent.memory.cognee.coordinator import CogneeCoordinator
    from agent.memory.embedding import Embedder, EmbeddingWorker
    from agent.memory.memory_store import MemoryStore
    from agent.memory.navigation import MemoryNavigation
    from agent.mind.mind import Mind
    from agent.skills.runtime import SkillRuntime
    from agent.storage.data_center import DataCenter
    from agent.workflow.engine import WorkflowEngine
    from entities.sticker.worker import ImageIndexWorker


def wire_runtime(
    *,
    mind: "Mind",
    skills: SkillRuntime,
    delegation_manager: DelegationManager,
    workflow_engine: "WorkflowEngine",
    auto_capture_pipeline: "AutoCapturePipeline",
    data_center: "DataCenter",
    memory_store: "MemoryStore",
    memory_navigation: MemoryNavigation | None,
    embedder: "Embedder",
    embedding_worker: "EmbeddingWorker",
    cognee_client: Optional["CogneeClient"],
    cognee_coordinator: Optional["CogneeCoordinator"],
    image_index_worker: "ImageIndexWorker",
    hooks_llm_runtime: Optional["HookRuntime"] = None,
) -> None:
    """统一施绑全部晚绑定端口并接线跨模块回调。

    由 bootstrap 的 assemble_runtime 尾部调用一次；端口清单与
    core.latebind 注册表对齐，遗漏由 check_health 的 assert_wired 暴露。
    """
    from functools import partial

    from agent.channel.output_tools import conversation_data_port
    from agent.channel.receipts import receipt_sink
    from agent.delegation.delegate_tool import delegation_manager_port
    from agent.memory.access import sessions_port
    from agent.memory.auto_capture import auto_capture_port
    from agent.memory.cognee.runtime import cognee_client_port, cognee_coordinator_port
    from agent.memory.embedding.worker import attach_pending_backlogs, embedding_worker_port
    from agent.memory.graph.tools import graph_store_port
    from agent.memory.tools import MemoryToolDeps, memory_tools_port
    from agent.mind.execution.receipts import apply_receipt
    from agent.mind.tools.core import compressor_port
    from agent.mind.tools.ports import mind_port
    from agent.planning.tracker import planning_store_port
    from agent.runtime.skill_dependencies import skill_mcp_snapshot
    from agent.skills.dependencies import mcp_status_port
    from agent.skills.execution import check_required_skills
    from agent.skills.tools import SkillToolDeps, skill_tools_port
    from agent.storage.conversation_fold import fold_data_port
    from agent.task.tools import task_engine_port
    from core.tool_preconditions import tool_precondition_port
    from entities.sticker.worker import image_index_worker_port
    tool_precondition_port.set(partial(check_required_skills, skills.store))
    mcp_status_port.set(skill_mcp_snapshot)

    # 思维工具组（scheduler / session_tools / short_term_tools 共用）
    mind_port.set(mind)
    task_engine_port.set(mind.heartbeat_engine)
    from agent.execution_control import execution_control_port, execution_stop_handler
    execution_control_port.set(execution_stop_handler(mind, delegation_manager))

    # agent → entities 跨层桥（消费方 agent 侧声明端口，此处以 entities 实现施绑）
    from agent.mind.execution.compression import file_state_cache_port
    from agent.mind.execution.media_pipeline import image_index_submit_port
    from agent.mind.execution.result_pipeline import shell_persist_port
    from agent.utils.workspace import WorkspacePathFns, workspace_paths_port
    from entities.filesystem import file_state
    from entities.filesystem.paths import (
        check_sandbox,
        get_workspace_root,
        resolve_workspace_path,
        sandbox_enabled,
    )
    from entities.filesystem.shell_state import persist_output
    from entities.sticker.worker import submit_image

    workspace_paths_port.set(WorkspacePathFns(
        get_root=get_workspace_root,
        resolve=resolve_workspace_path,
        allowed=lambda p: (not sandbox_enabled()) or check_sandbox(p),
    ))
    file_state_cache_port.set(file_state)
    shell_persist_port.set(persist_output)
    image_index_submit_port.set(submit_image)

    # 思维与技能服务（工具层经端口消费）
    sessions_port.set(data_center.sqlite.sessions)
    compressor_port.set(mind.compressor)
    delegation_manager_port.set(delegation_manager)
    auto_capture_port.set(auto_capture_pipeline)
    skill_tools_port.set(SkillToolDeps(skills.store, skills.matcher))

    # 工作流引擎（journal 化 DAG 编排；workflow_* 工具组消费）
    from agent.workflow.tools import workflow_engine_port
    workflow_engine_port.set(workflow_engine)

    # LLM 钩子面运行时（组合根实例化后分发；事件装配由调用方在施绑后 start）
    from agent.hooks_llm import hooks_llm_runtime_port
    hooks_llm_runtime_port.set(hooks_llm_runtime)

    # 语音段交付（agent/voice 端口；经 AgentApp 统一入口转 Everything 进消息管线）
    from agent.voice.deliver import deliver_utterance
    from agent.voice.session import voice_sink_port
    voice_sink_port.set(deliver_utterance)

    # 记忆存储族（memory/graph/planning 工具组共用同一 MemoryStore）
    from agent.memory.hub import register_provider as register_hub_provider
    register_hub_provider(memory_store)
    memory_tools_port.set(MemoryToolDeps(memory_store, embedder, memory_navigation))
    graph_store_port.set(memory_store)
    planning_store_port.set(memory_store)

    # 会话数据（输出工具回写历史 / 对话折叠工具）
    conversation_data_port.set(data_center.conversation_data)
    receipt_sink.set(partial(apply_receipt, mind))
    fold_data_port.set(data_center.conversation_data)

    # 出站哨兵：在途回复 scope 读取器（Mind._active_scopes 单一事实源）
    from agent.channel.outbound_guard import bind_reply_scopes
    bind_reply_scopes(lambda: mind.active_reply_scopes)

    # Embedding 后台 worker（施绑后挂载施绑前挂起的外部 backlog 注册）
    embedding_worker_port.set(embedding_worker)
    attach_pending_backlogs(embedding_worker)
    embedding_worker.register_backlog("skills", skills.curator.backfill_vectors)

    # Cognee 可选后端：初始化失败时以 None 施绑（None 是合法绑定值）
    cognee_client_port.set(cognee_client)
    cognee_coordinator_port.set(cognee_coordinator)

    # ladybug 失控看门狗的重启通道（agent 侧声明端口，entities.devops 实现施绑）
    from agent.memory.cognee.ladybug_guard import native_restart_port
    from entities.devops.service import request_restart
    native_restart_port.set(request_restart)

    # 图片索引 worker（entities 层端口，agent 组合根施绑）
    image_index_worker_port.set(image_index_worker)

    # 折后预热钩子（storage 层不反向依赖 mind，经注入解耦）
    from agent.context.preparation import model_context
    from agent.context.prewarm import prewarm_scope_cache
    from agent.storage.conversation_fold import conversation_folder

    async def prewarm(scope_type: str, scope_id: str) -> None:
        from agent.llm.providers import ProviderError
        from agent.mind.model_route import execution_client, runtime_router

        router = runtime_router(mind.models)
        try:
            client = execution_client(mind.models, purpose="reply")
            if router:
                from agent.llm.llm_client import LLMClient
                from agent.llm.model_router import Requirements
                if isinstance(client, LLMClient):
                    router.require(client, Requirements(), "internal", fallback=False)
        except ProviderError:
            return
        models_summary, direct_vision = model_context(client, mind.models.llm_manager)
        await prewarm_scope_cache(
            scope_type, scope_id, context=mind.context, char=mind.char,
            models_summary=models_summary, direct_vision=direct_vision,
            retriever=mind.retriever, conversation_data=mind.conversation_data, client=client,
            get_tools=mind.tool_assembly.get_active_tool_schemas,
            timeout=mind.config.llm_timeout * 20,
        )

    conversation_folder.set_prewarm_hook(prewarm)
