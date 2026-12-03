"""运行时引导流程 -- 基于频道系统的模块化初始化。

每个步骤独立 import，通过 FlowMachine blackboard 传递数据。
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Coroutine

from core.flow import FlowMachine, result_key
from core.log import log


class BK:
    """Bootstrap blackboard 键名常量。"""

    STORAGE = result_key("init_storage")
    LLM = result_key("init_llm")
    CHANNEL = result_key("init_channel_system")
    PERSONA = result_key("init_persona")
    MEMORY = result_key("init_memory")


# 持有后台任务引用，避免 fire-and-forget 任务被 GC 提前回收
_background_tasks: set[asyncio.Task] = set()


def _spawn_background(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task:
    """创建后台任务并保活引用，任务结束后自动从集合移除。"""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


async def cancel_background_tasks() -> None:
    """取消并等待所有 bootstrap 后台任务（关停前置步骤，由 Application 宿主调用）。"""
    tasks = [t for t in _background_tasks if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def create_bootstrap() -> FlowMachine:
    """构建运行时初始化流程并返回 FlowMachine 实例。"""
    machine = FlowMachine()

    @machine.node(skip_on_error=False, depends_on=[])
    async def init_storage():
        from agent.runtime.volumes import ensure_volume_modules
        from agent.storage.data_center import create_data_center
        from agent.storage.volume_restore import consume_pending_restores
        from core.lifecycle import Lifecycle

        # 重启落盘的卷恢复交换：任何存储连接打开前完成文件替换
        ensure_volume_modules()
        restores = consume_pending_restores()
        failed = [item["volume_id"] for item in restores if not item["ok"]]
        if failed:
            raise RuntimeError(f"存储卷恢复失败，拒绝打开可能未完成交换的数据: {', '.join(failed)}")

        data_center = create_data_center()
        Lifecycle.register("data_center", data_center, cleanup=data_center.sqlite.close, critical_cleanup=True)
        log("DataCenter 已创建")
        return data_center

    @machine.node(skip_on_error=False, depends_on=[])
    async def init_llm():
        from agent.llm import get_llm_manager
        from core.lifecycle import Lifecycle
        from core.network.status import proxy_observations

        Lifecycle.register("proxy_observations", proxy_observations, cleanup=proxy_observations.clear)
        manager = get_llm_manager()
        Lifecycle.register("llm_manager", manager, cleanup=manager.close)
        # 手改 llm_clients.json 热重载：mtime 轮询触发 reconcile（进程内写入
        # 也会 bump mtime，reconcile diff 为空即 no-op，与频道配置同纪律）
        from agent.channel.config_watcher import get_config_watcher

        def reload_models() -> None:
            manager.reload_from_disk()

        get_config_watcher().watch(manager.config_path, reload_models)
        llm = manager.get_default()
        log(f"LLM 默认客户端: {llm.config.name} ({llm.config.model})")
        return {"manager": manager, "llm": llm}

    @machine.node(skip_on_error=True, depends_on=["init_storage"])
    async def init_audio():
        """音频核心库：建库（声纹 v2 模型，版本门自动处理旧库）。"""
        from agent.audio import get_audio_store
        from core.lifecycle import Lifecycle

        store = get_audio_store()

        async def _init() -> None:
            await store.initialize()

        Lifecycle.register("audio_store", store, cleanup=store.close, on_start=_init)

    @machine.node(skip_on_error=True, depends_on=["init_storage"])
    async def init_face():
        """人脸核心库：建库（人物档案/样本池/出现事件，版本门自动处理旧库）。"""
        from agent.vision.face import get_face_store
        from core.lifecycle import Lifecycle

        store = get_face_store()

        async def _init() -> None:
            await store.initialize()

        Lifecycle.register("face_store", store, cleanup=store.close, on_start=_init)

    @machine.node(skip_on_error=False, depends_on=[])
    async def init_channel_system():
        """初始化频道管理器和输入管道。"""
        from agent.channel import InputPipeline, get_channel_manager
        cm = get_channel_manager()
        pipeline = InputPipeline()
        return {"channel_manager": cm, "pipeline": pipeline}

    @machine.node(skip_on_error=True, depends_on=["init_storage"])
    async def migrate_legacy_configs():
        """迁移既有实体和判断配置，并更新仍为出厂文本的记忆规则。"""
        from agent.memory.rules_doc import upgrade_stock_rules
        from agent.runtime.config_migrate import migrate_judgment_config, migrate_legacy_entity_configs
        migrate_legacy_entity_configs()
        migrate_judgment_config()
        upgrade_stock_rules()

    @machine.node(skip_on_error=True, depends_on=[])
    async def register_entities():
        from entities import discover_entities
        discover_entities()

    @machine.node(skip_on_error=True, depends_on=["register_entities"])
    async def import_api_registry():
        from core.entity import EntityRegistry
        EntityRegistry.import_from_api_registry()

    @machine.node(skip_on_error=True, depends_on=["register_entities"])
    async def init_mcp():
        from core.lifecycle import Lifecycle
        from entities.mcp.bridge import MCPBridge, set_mcp_bridge
        from entities.mcp.config import load_mcp_config
        from entities.mcp.manage_tools import register_mcp_tools

        config = load_mcp_config()
        bridge = MCPBridge(config=config)
        set_mcp_bridge(bridge)
        Lifecycle.register("mcp_bridge", bridge, cleanup=bridge.shutdown)
        register_mcp_tools()

        log(f"MCP Bridge: {len(config.servers)} servers")
        enabled_count = sum(1 for s in config.servers if s.enabled)
        if enabled_count:
            _spawn_background(
                asyncio.to_thread(bridge.connect_all),
                name="mcp-autoconnect",
            )
            log(f"MCP: {enabled_count} servers connecting in background...")

    @machine.node(skip_on_error=False, depends_on=[])
    async def init_persona():
        from agent.runtime.factory import load_persona
        char = load_persona()
        return char

    @machine.node(skip_on_error=False, depends_on=["init_storage", "init_llm"])
    async def init_memory():
        from agent.memory.embedding import get_embedder
        from agent.memory.memory_migrate import migrate_memories_to_md, needs_migration
        from agent.memory.memory_store import MemoryStore
        from agent.memory.memory_sync import sync_files
        from core.lifecycle import Lifecycle

        store = MemoryStore()
        db_path = store._db_path
        embedder = get_embedder("text")

        await store._get_db()
        Lifecycle.register("memory_store", store, cleanup=store.close, critical_cleanup=True)

        from agent.llm import get_llm_manager
        embed_client = get_llm_manager().get_embedding_client()
        log(
            f"MemoryStore: db={db_path}, "
            f"embedding={'可用 (' + embed_client.config.name + ')' if embed_client else 'FTS-only'}"
        )

        from agent.memory.notes import get_memory_dir
        memory_dir = get_memory_dir()
        memory_dir.mkdir(parents=True, exist_ok=True)

        if await needs_migration(db_path):
            try:
                count = await migrate_memories_to_md(db_path, memory_dir)
                log(f"数据迁移: {count} 条记忆已导出到 {memory_dir}")
            except Exception as exc:
                log(f"数据迁移失败（不影响启动）: {exc}", "WARNING")

        try:
            stats = await sync_files(store, embedder, memory_dir)
            if stats["synced"] or stats["removed"]:
                log(f"文件索引同步: {stats}")
        except Exception as exc:
            log(f"文件索引同步失败（不影响启动）: {exc}", "WARNING")

        cognee_client = None
        cognee_coordinator = None
        try:
            from agent.memory.cognee.client import CogneeClient
            from agent.memory.cognee.config import load_cognee_config
            from agent.memory.cognee.coordinator import CogneeCoordinator
            from core.storage_volume import get_volume_registry

            cognee_config = load_cognee_config()
            get_volume_registry().mark_active("cognee", cognee_config.absolute_data_root)
            cognee_client = CogneeClient(cognee_config, source_mappings=store.projection_state.publication_sources)
            cognee_coordinator = CogneeCoordinator(store, cognee_client, cognee_config)
            Lifecycle.register(
                "cognee_memory",
                cognee_coordinator,
                cleanup=cognee_coordinator.close,
                on_quiesce=cognee_coordinator.quiesce,
                critical_cleanup=True,
            )
            await cognee_coordinator.start()
            availability = cognee_client.availability()
            log(
                f"Cognee: enabled={cognee_config.enabled}, "
                f"installed={availability.installed}, ready={availability.ready}"
            )
        except Exception as exc:
            log(f"Cognee 可选后端初始化失败（已降级）: {exc}", "WARNING")

        return {
            "store": store,
            "embedder": embedder,
            "memory_dir": memory_dir,
            "cognee_client": cognee_client,
            "cognee_coordinator": cognee_coordinator,
        }

    @machine.node(skip_on_error=False, depends_on=["register_entity_lifecycles"])
    async def register_internal_tools():
        """激活内部 deferred 工具组（依赖引用经 wiring.wire_runtime 统一施绑）。

        各工具模块 import 时完成 deferred 注册，本节点只按组弹出激活；
        agent.task.tools 挂在 planning 组，须在 planning 激活前 import。
        """
        import agent.audio.context  # noqa: F401
        import agent.audio.gen_tools  # noqa: F401
        import agent.audio.tools  # noqa: F401
        import agent.audio.worker  # noqa: F401
        import agent.channel.manage_tools  # noqa: F401
        import agent.channel.output_tools  # noqa: F401
        import agent.memory.conversation_tools  # noqa: F401
        import agent.memory.graph.tools  # noqa: F401
        import agent.memory.profile_tools  # noqa: F401
        import agent.memory.tools  # noqa: F401
        import agent.model_assets  # noqa: F401
        import agent.planning.tools  # noqa: F401
        import agent.realtime.context  # noqa: F401
        import agent.realtime.tools  # noqa: F401
        import agent.retrieval.tools  # noqa: F401
        import agent.skills.tools  # noqa: F401
        import agent.storage.conversation_fold  # noqa: F401
        import agent.task.tools  # noqa: F401
        import agent.vision.context  # noqa: F401
        import agent.vision.face.context  # noqa: F401
        import agent.vision.face.tools  # noqa: F401
        import agent.vision.gen_tools  # noqa: F401
        import agent.vision.tools  # noqa: F401

        # 内部提供者注册：内部模型利用（llm_clients 模型链）接入各核心路由
        from agent.audio.models_asr import register_models_asr
        from agent.memory.graph.tools import _resolve_alias
        from agent.memory.notes import register_notes_tools
        from agent.tts.builtin import register_builtin_tts_providers
        from core.tool_registry import activate_group
        register_models_asr()
        register_builtin_tts_providers()

        mem = machine.get(BK.MEMORY)
        # 关系图谱别名解析桥（store 侧接线，工具依赖经 wiring 端口施绑）
        mem["store"].graph.set_alias_resolver(_resolve_alias)

        count = activate_group("memory", "长期记忆 - 记忆存储、语义检索、标签索引、遗忘")
        log(f"💾 内部记忆工具已注册 ({count} 个)", tag="思维")
        count = activate_group("graph", "关系图谱 - 人物/概念关系网络的结构化存储与查询")
        log(f"🕸 关系图谱工具已注册 ({count} 个)", tag="思维")
        activate_group("planning", "目标规划管理 - 创建执行计划、追踪目标进度")
        count = activate_group("output", "消息输出 — 向频道发送文本、图片、语音、文件等")
        log(f"统一输出工具已注册 ({count} 个)", tag="通道")
        count = activate_group(
            "skills",
            "技能 - 经验技能的创建、检索、合并与策展，及外部技能源（可插拔商店）的搜索与安装",
        )
        log(f"🎓 技能工具已注册 ({count} 个)", tag="技能")
        count = activate_group("audio", "音频 - 声纹身份管理、声纹识别、语音转写检索与编辑、语音合成与音色管理、音乐生成")
        log(f"🎧 音频工具已注册 ({count} 个)", tag="音频")
        count = activate_group("vision", "视觉 - 视觉源查看、画面监视与视觉源管理、图片/视频理解与生成、人脸身份管理与识别")
        log(f"👁 视觉工具已注册 ({count} 个)", tag="视觉")
        count = activate_group("retrieval", "检索 - 联网检索、网页读取、仓库文档、HTTP 请求、文件下载、文档重排序")
        log(f"🔎 检索工具已注册 ({count} 个)", tag="检索")
        count = activate_group("voice", "语音 - 实时通话状态查询、主动语音输出、本地模型安装维护")
        log(f"🎙 语音工具已注册 ({count} 个)", tag="语音")
        from agent.audio.worker import register_backlog as register_audio_backlog
        register_audio_backlog()
        register_notes_tools(memory_dir=mem.get("memory_dir"))

        from agent.memory.embedding import EmbeddingWorker
        from core.lifecycle import Lifecycle
        from entities.sticker.worker import ImageIndexWorker

        embedding_worker = EmbeddingWorker(mem["store"], mem["embedder"])
        Lifecycle.register(
            "embedding_worker", embedding_worker,
            on_start=embedding_worker.start, cleanup=embedding_worker.close,
        )
        image_index_worker = ImageIndexWorker()
        Lifecycle.register(
            "image_index_worker", image_index_worker,
            on_start=image_index_worker.start, cleanup=image_index_worker.close,
        )

        # 人脸入库 worker：入站图片/视觉帧后台识别（检测→建档→事件→face_scope 打标）
        # 单例经 worker.set_face_worker 登记，media_pipeline/buffer 经 submit_face_image 投递
        from agent.vision.face.worker import FaceIngestWorker, set_face_worker
        face_worker = FaceIngestWorker()
        await face_worker.start()
        set_face_worker(face_worker)
        Lifecycle.register(
            "face_ingest_worker", face_worker,
            cleanup=face_worker.close,
        )
        return {"image_index_worker": image_index_worker, "embedding_worker": embedding_worker}

    @machine.node(skip_on_error=True,
                  depends_on=["register_entities", "init_memory", "init_audio"])
    async def register_entity_lifecycles():
        """扫描并调用所有实体的 register_lifecycle() 启动钩子。

        实体自治规范：entities/<name>/__init__.py 暴露 register_lifecycle()
        即在此时被自动调用，无需在 bootstrap 中硬编码。
        """
        from entities import discover_entity_lifecycles
        await discover_entity_lifecycles()


    @machine.node(
        skip_on_error=False,
        depends_on=["init_channel_system", "init_persona", "init_memory", "register_internal_tools"],
    )
    async def assemble_runtime():
        """创建运行时模型状态，装配执行服务后发布并统一施绑。"""
        from agent.config import get_mind_config
        from agent.runtime.assistant import AgentAssistant
        from agent.runtime.factory import create_mind
        from agent.runtime.runtime import AgentRuntime
        from agent.runtime.singleton import set_runtime
        from agent.runtime.wiring import wire_runtime

        data_center = machine.get(BK.STORAGE)
        llm_data = machine.get(BK.LLM)
        ch_data = machine.get(BK.CHANNEL)
        char = machine.get(BK.PERSONA)
        mem = machine.get(BK.MEMORY)

        channel_manager = ch_data["channel_manager"]
        pipeline = ch_data["pipeline"]

        runtime = AgentRuntime(
            channel_manager=channel_manager, pipeline=pipeline, char=char,
            config=get_mind_config(), data_center=data_center,
            llm=llm_data["llm"],
            llm_manager=llm_data["manager"],
            memory_store=mem["store"], embedder=mem["embedder"],
        )
        mind = create_mind(runtime)
        import agent.workflow.tools  # noqa: F401  # 注册工作流工具
        from agent.memory.auto_capture import AutoCapturePipeline
        from agent.workflow.engine import WorkflowEngine
        from core.tool_registry import activate_group

        workflow_engine = WorkflowEngine(mind.background_tasks, runtime.delegation_manager)
        count = activate_group("workflow", "工作流 - 可恢复的多步骤编排（断点续跑/门控重跑）")
        log(f"🧩 工作流工具已注册 ({count} 个)", tag="工作流")
        auto_capture_pipeline = AutoCapturePipeline(runtime, runtime.data_center.sqlite)
        assistant = AgentAssistant(mind)
        pipeline.register_agent(assistant)

        runtime.mind = mind
        runtime.pfc = mind.pfc
        runtime.assistant = assistant
        runtime.workflow_engine = workflow_engine
        set_runtime(runtime)

        # 晚绑定统一施绑（mind 工具组 / cognee 可选后端 / sticker worker + 跨模块回调），
        # 漏接线由 check_health 的 assert_wired 暴露为启动红字
        tools_ctx: dict[str, Any] = machine.get_result("register_internal_tools") or {}
        # LLM 钩子面运行时：实例化后随统一施绑分发（本节点只创建，事件装配
        # 由 runtime.start 在施绑后进行，避免订阅早于端口就绪）
        from agent.hooks_llm import HookRuntime
        hooks_llm_runtime = HookRuntime(mind)
        wire_runtime(
            mind=mind,
            skills=runtime.skills, delegation_manager=runtime.delegation_manager,
            workflow_engine=workflow_engine,
            auto_capture_pipeline=auto_capture_pipeline,
            data_center=data_center,
            memory_store=mem["store"], memory_navigation=runtime.memory_navigation,
            embedder=mem["embedder"],
            embedding_worker=tools_ctx["embedding_worker"],
            cognee_client=mem.get("cognee_client"),
            cognee_coordinator=mem.get("cognee_coordinator"),
            image_index_worker=tools_ctx["image_index_worker"],
            hooks_llm_runtime=hooks_llm_runtime,
        )
        hooks_llm_runtime.start()
        # 注册为 Lifecycle 组件：关停时经 cleanup 做 drain——先停订阅切断新触发
        # （进水口），再等运行中的钩子收尾（思考后收），与全局 drain 语义一致
        from agent.hooks.runner import script_hook_runtime
        from agent.mind.diagnostics import execution_diagnostics
        from core.hooks import hook_journal
        from core.lifecycle import Lifecycle
        from core.tool_gate import tool_gate
        tool_gate.start()
        Lifecycle.register("tool_gate", tool_gate, cleanup=tool_gate.close, on_quiesce=tool_gate.quiesce)
        Lifecycle.register("execution_diagnostics", execution_diagnostics,
                           on_start=execution_diagnostics.start, cleanup=execution_diagnostics.stop)
        await Lifecycle.start_one("execution_diagnostics")
        Lifecycle.register("push_hub", mind.push_hub, cleanup=mind.push_hub.close)
        Lifecycle.register("background_tasks", mind.background_tasks, cleanup=mind.background_tasks.close,
                           critical_cleanup=True)
        Lifecycle.register("delegation", runtime.delegation_manager,
                           cleanup=runtime.delegation_manager.close, on_quiesce=runtime.delegation_manager.quiesce,
                           critical_cleanup=True)
        Lifecycle.register("hook_journal", hook_journal, cleanup=hook_journal.clear)
        from agent.judgment.health import judgment_health
        Lifecycle.register("judgment_health", judgment_health, on_start=judgment_health.start, cleanup=judgment_health.close)
        Lifecycle.register(
            "script_hooks", script_hook_runtime,
            on_start=script_hook_runtime.start, cleanup=script_hook_runtime.drain,
        )
        Lifecycle.register(
            "hooks_llm", hooks_llm_runtime,
            cleanup=hooks_llm_runtime.drain, on_quiesce=hooks_llm_runtime.stop,
        )
        from agent.storage.conversation_fold import conversation_folder
        Lifecycle.register(
            "conversation_folder", conversation_folder,
            cleanup=conversation_folder.aclose,
        )
        # 先等待工作流任务终止，再关闭 journal 连接。
        Lifecycle.register(
            "workflow_engine", workflow_engine,
            cleanup=workflow_engine.aclose, critical_cleanup=True,
        )

        log(
            f"AgentRuntime 已组装: chat={llm_data['llm'].config.name} "
            f"({llm_data['llm'].config.model})"
        )
        return runtime

    @machine.node(skip_on_error=False, depends_on=["assemble_runtime"])
    async def start_agent():
        """启动 AgentApp 事件循环和 Assistant 心跳。"""
        from agent.runtime.agent_app import get_agent_app
        from agent.runtime.singleton import require_runtime
        from core.lifecycle import Lifecycle

        runtime = require_runtime()
        runtime.assistant.start()

        app = get_agent_app()
        await app.start()

        Lifecycle.register("agent_app", app, cleanup=app.stop)
        Lifecycle.register("assistant", runtime.assistant, cleanup=runtime.assistant.stop,
                           on_quiesce=runtime.mind.driver.quiesce, critical_cleanup=True)
        Lifecycle.register("mind_executions", runtime.mind.interrupts,
                           on_quiesce=runtime.mind.interrupts.quiesce,
                           cleanup=runtime.mind.interrupts.drain, critical_cleanup=True)
        log("AgentApp + Assistant 已启动")

    @machine.node(skip_on_error=True, depends_on=["assemble_runtime"])
    async def restore_states():
        """恢复持久化的工具/实体状态覆盖（失败不影响启动）。"""
        from agent.runtime.state_restore import (
            apply_entity_states,
            apply_tool_overrides,
            load_custom_tags,
        )
        from core.entity import EntityRegistry, EntityType

        apply_tool_overrides()
        apply_entity_states()
        load_custom_tags()

        tool_count = len(EntityRegistry.get_by_type(EntityType.TOOL))
        entity_count = len(EntityRegistry.get_all())
        catalog_count = len(EntityRegistry.get_entity_catalog())
        log(f"实体就绪: tools={tool_count}, entities={entity_count}, groups={catalog_count}")

    @machine.node(skip_on_error=True, depends_on=["assemble_runtime"])
    async def prepare_retrieval_services():
        """注册独立检索服务的后台启动与装配状态，不阻塞主运行时。"""
        import agent.retrieval.deployment_context  # noqa: F401
        from agent.retrieval.deployment import get_deployment
        get_deployment()

    @machine.node(skip_on_error=True, depends_on=["assemble_runtime", "prepare_retrieval_services"])
    async def start_context_providers():
        """启动所有上下文提供者的生命周期（on_start）。"""
        from core.context_provider import ContextProviderRegistry
        from core.lifecycle import Lifecycle

        await ContextProviderRegistry.start_all()
        Lifecycle.register(
            "context_providers", None,
            cleanup=ContextProviderRegistry.stop_all,
        )
        provider_count = len(ContextProviderRegistry.get_all())
        if provider_count:
            log(f"上下文提供者已启动: {provider_count} 个", tag="启动")

    @machine.node(skip_on_error=True, depends_on=["init_channel_system"])
    async def register_channels():
        """注册频道配置 schema（含旧配置迁移），并自动发现注册所有已启用的频道。"""
        from agent.channel import get_channel_manager
        from agent.channel.config import register_channel_schemas
        from channels import discover_channels
        register_channel_schemas()
        cm = get_channel_manager()
        for channel in discover_channels():
            cm.register(channel)

    @machine.node(skip_on_error=True, depends_on=["register_entities", "register_channels"])
    async def watch_module_dirs():
        """注册 entities/ 与 channels/ 目录结构监听：目录增删自动触发热插拔同步。

        登记于 discover 完成之后，启动期的初始结构不会触发同步；
        代码原地修改不监听（经 Web 刷新手动热更，避免保存即打断运行）。
        """
        from agent.channel.config import channels_dir
        from agent.channel.config_watcher import get_config_watcher
        from core.config import get_config_bool, register_configs_safe
        from entities.hotplug import _entities_dir

        register_configs_safe({
            "system/hotplug": {
                "hotplug_watch_enabled": {
                    "description": "监听实体/频道目录增删并自动热插拔（代码修改经刷新按钮手动热更）",
                    "default": True,
                },
            },
        })

        def _on_entities_changed() -> None:
            if not get_config_bool("hotplug_watch_enabled", True):
                return
            from core.async_helper import spawn
            from entities.hotplug import sync_entities
            spawn(sync_entities(), name="hotplug.entities")

        def _on_channels_changed() -> None:
            if not get_config_bool("hotplug_watch_enabled", True):
                return
            from agent.channel.hotplug import sync_channels
            from core.async_helper import spawn
            spawn(sync_channels(), name="hotplug.channels")

        watcher = get_config_watcher()
        watcher.watch_dir(str(_entities_dir()), _on_entities_changed, marker="tools.py")
        watcher.watch_dir(str(channels_dir()), _on_channels_changed, marker="adapter.py")

    @machine.node(skip_on_error=False, depends_on=["register_channels", "start_agent"])
    async def register_channel_services():
        """频道与看门狗注册进 Lifecycle：on_start 后台启动，cleanup 逆序回收。

        注册在 start_agent 之后，关停时频道先于 assistant/mind 停止（drain 语义：
        先停消息进水口，再收思考与资源）。
        """
        from agent.channel import get_channel_manager
        from agent.channel.supervision import (
            is_supervisor_enabled,
            start_channel_supervisor,
            stop_channel_supervisor,
        )
        from core.lifecycle import Lifecycle

        cm = get_channel_manager()
        start_task: asyncio.Task[None] | None = None

        async def _start_channels() -> None:
            nonlocal start_task

            async def _run() -> None:
                try:
                    await cm.start_all()
                    log("全部频道启动流程完成", tag="启动")
                except Exception as exc:
                    log(f"频道后台启动异常: {exc}", "ERROR", tag="启动")

            start_task = asyncio.create_task(_run(), name="agent.channels_start")

        async def _stop_channels() -> None:
            if start_task and not start_task.done():
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await start_task
            try:
                await cm.stop_all()
            except BaseException:
                pass

        Lifecycle.register(
            "channels", cm, on_start=_start_channels, cleanup=_stop_channels,
        )
        if is_supervisor_enabled():
            def start_supervisor() -> None:
                start_channel_supervisor(cm)

            Lifecycle.register(
                "channel_supervisor", None,
                on_start=start_supervisor,
                cleanup=stop_channel_supervisor,
            )
        # 实时语音会话入 Lifecycle：进程退出时不再依赖 WS 断连的隐式清理
        # （Web 关停超时强取消路径下 finally 里的 await 不可靠）
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        Lifecycle.register(
            "realtime_engine", engine, cleanup=engine.shutdown_all_sessions,
        )

    @machine.node(skip_on_error=True, depends_on=["start_agent"])
    async def recover_unanswered():
        """启动恢复（后台执行，不阻塞 bootstrap 收尾与 WebUI 端口开放）：

        1. 未回复消息补回：feel() 先把消息写入 DB 再入内存队列，进程在
           "已收到未回复"窗口期重启后，消息在 DB 里但回复触发器已丢——
           扫描各 scope 最后一条消息，若是窗口期内的真用户消息则重新入队，
           让她"醒来后看到错过的消息"（复用提醒 catch-up 范式）。
        2. PFC 待办 replay：pending_tasks 表中未消费的画像分析/通用任务
           重新入队（消费时才删行，replay 后再次崩溃也不丢）。
        """
        _spawn_background(_recover_unanswered(), name="recover-unanswered")

    async def _recover_unanswered() -> None:
        try:
            await _do_recover_unanswered()
        except Exception as exc:
            log(f"启动恢复失败: {exc}", "ERROR", tag="启动")

    async def _do_recover_unanswered() -> None:
        import time

        from agent.runtime.singleton import require_runtime
        from core.config import get_config_bool, get_config_float

        rt = require_runtime()
        mind = rt.mind
        sqlite = rt.data_center.sqlite

        # ---- B: PFC 待办 replay ----
        if get_config_bool("pfc_persist_enabled", True):
            rows = await sqlite.load_pending_tasks()
            if rows:
                restored = mind.pfc.restore_persisted_tasks(rows)
                if restored:
                    log(f"PFC 待办已恢复: {restored} 条", tag="启动")

        # ---- A: 未回复消息补回 ----
        if not get_config_bool("recovery_unanswered_enabled", True):
            return
        max_age_hours = get_config_float("recovery_max_age_hours", 24.0)
        cutoff_ns = time.time_ns() - int(max_age_hours * 3600 * 1e9)

        from agent.context.message_schema import is_genuine_user_message

        last_msgs = await sqlite.list_scopes_with_last_message()
        recovered = 0
        for row in last_msgs:
            if row["role"] != "user" or row["ts_ns"] < cutoff_ns:
                continue
            # 入库时 trigger_mind=False 的消息（如 require_mention 下非 @ 群消息）
            # 当时就被判定为不触发思考，重启恢复不应补回
            if not row.get("trigger_mind", True):
                continue
            if not is_genuine_user_message({"role": "user", "content": row["content"]}):
                continue
            scope = f"{row['scope_type']}_{row['scope_id']}"
            preview = row["content"][:300]
            await mind.pfc.enqueue_reply(
                scope, row["adapter_key"], preview,
                f"[系统] 进程重启前你收到了这条消息但尚未回复（对话历史中可见其完整内容）：\n"
                f"{preview}\n请现在补回处理。",
            )
            recovered += 1
        if recovered:
            log(f"未回复消息恢复: {recovered} 个 scope 重新入队", tag="启动")
            mind.driver.request_cycle()

    @machine.node(skip_on_error=True, depends_on=["start_agent"])
    async def recover_interrupted():
        """崩溃尾部恢复（后台执行）：扫描上一次进程崩溃/SIGKILL 残留的
        回复检查点，向对应会话注入"上次被中断"元消息（写 DB，下次会话可见）。
        与 recover_unanswered 职责分离：这里只保证模型知道上次中断了。"""
        _spawn_background(_recover_interrupted(), name="recover-interrupted")

    async def _recover_interrupted() -> None:
        from core.config import get_config_bool
        if not get_config_bool("recovery_interrupted_enabled", True):
            return
        from agent.delegation.recovery import recover_interrupted_delegations
        from agent.mind.execution.recovery import (
            collect_crash_context,
            recover_interrupted_replies,
        )
        from agent.runtime.singleton import require_runtime
        try:
            mind = require_runtime().mind
            # 消费上次崩溃状态（守护脚本写入 + 系统崩溃报告关联），仅注入一次
            crash_context = collect_crash_context()
            recovered = await recover_interrupted_replies(mind.conversation_data.router, crash_context)
            # 委托崩溃恢复同范式：账本未闭合条目 → 中断元消息（独立于回复检查点）
            await recover_interrupted_delegations(mind, is_live=require_runtime().delegation_manager.is_running)
            # 工作流崩溃收敛同范式：running 残留 → stopped(interrupted)，可续跑
            from agent.workflow.recovery import recover_interrupted_workflows
            await recover_interrupted_workflows(mind, require_runtime().workflow_engine)
            # 恢复流程已执行（无论是否有检查点要处理），崩溃上下文不再保留：
            # 提前标记会让恢复失败时上下文永久丢失
            if crash_context:
                from core.crash_report import mark_crash_reported
                mark_crash_reported()
            if crash_context and not recovered:
                # 无进行中的回复检查点（如空闲时崩溃）：推送全局通知让她知晓崩溃经过，
                # 并唤醒一轮思维（她的重启报到技能会接管后续向主人报平安）
                mind.push_hub.push(
                    "", "system",
                    f"进程异常重启完成。{crash_context}\n"
                    "请检查自身状态并向主人报到（可经 devops 工具 get_crash_report 复查详情）。",
                    trigger=False,
                )
                mind.driver.request_cycle()
        except Exception as exc:
            log(f"崩溃尾部恢复失败: {exc}", "ERROR", tag="启动")

    @machine.node(skip_on_error=True, depends_on=["start_agent", "register_channel_services"])
    async def check_health():
        """启动健康检查 — 验证关键组件就绪状态。"""
        from agent.runtime.singleton import require_runtime
        from core.entity import EntityRegistry, EntityType
        from core.latebind import assert_wired

        issues: list[str] = []
        rt = require_runtime()

        # 晚绑定端口漏接线在此暴露（wire_runtime 遗漏即缺陷，不静默降级）
        for port_name in assert_wired():
            issues.append(f"晚绑定端口未施绑: {port_name}")

        if rt.memory_store:
            try:
                await rt.memory_store._get_db()
            except Exception as e:
                issues.append(f"MemoryStore 连接失败: {e}")

        tool_count = len(EntityRegistry.get_by_type(EntityType.TOOL))
        if tool_count == 0:
            issues.append("EntityRegistry 中无已注册工具")

        channels = rt.channel_manager.list_channels()
        if not channels:
            issues.append("无已注册频道")

        if issues:
            for issue in issues:
                log(f"健康检查警告: {issue}", "WARNING")
        else:
            log(
                f"健康检查通过: LLM={type(rt.llm).__name__}, "
                f"tools={tool_count}, channels={len(channels)}"
            )

    return machine


# ------------------------------------------------------------------
# 配置注册
# ------------------------------------------------------------------

_RECOVERY_CONFIGS = {
    "system/recovery": {
        "recovery_unanswered_enabled": {
            "description": "是否在启动时补回重启前收到但尚未回复的消息",
            "default": True,
        },
        "recovery_interrupted_enabled": {
            "description": "是否在启动时向崩溃残留的会话注入'上次回复被中断'元消息（崩溃尾部修复）",
            "default": True,
        },
        "recovery_max_age_hours": {
            "description": "未回复消息补回的最大年龄，超龄不再补回",
            "default": 24.0,
            "advanced": True,
            "unit": "小时",
        },
        "pfc_persist_enabled": {
            "description": "是否持久化 PFC 待办（画像分析/通用任务），重启后自动恢复执行",
            "default": True,
        },
    },
}

from core.config import register_configs_safe  # noqa: E402

register_configs_safe(_RECOVERY_CONFIGS)
