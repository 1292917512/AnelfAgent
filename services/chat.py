"""聊天服务 -- 消息发送、历史加载、bot 名称获取、计划取消与中断。"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent.llm.reply_reasoning import ReplyPreference, ReplyPreferencePatch
from agent.messages import build_entity_scope, build_session_scope_id, parse_scope_id
from agent.messages.execution_summary import EXECUTION_HEADER, parse_execution_summary
from agent.messages.media import MediaMessage
from agent.storage.session_state import MemoryMode, Receipt
from agent.storage.session_state import RequestConflict as RequestConflict
from core.async_helper import finish_owned
from core.log import log
from core.path import ConfigPaths
from core.tags import replace_tags, tag_label
from services._runtime import get_agent_app, get_runtime, is_ready, require_runtime
from services.file_references import display_reference_tag, expand_file_references, message_uploads
from services.workspace_context import WorkspaceContext, inject_workspace_context

UPLOAD_DIR = Path(ConfigPaths.UPLOAD_DIR).resolve()

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"}
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".flac", ".m4a", ".amr", ".opus"}
_VIDEO_EXTS = {".mp4", ".avi", ".mkv", ".mov", ".webm", ".flv"}


def normalize_web_scope_id(scope_id: str, chat_id: str | None = None) -> str:
    """历史与换向沿用发送端的自然会话规则，也接受已解析的存储键。"""
    adapter, base, session = parse_scope_id(scope_id.strip() or "web_user")
    target = chat_id if chat_id and chat_id != "default" else session
    return build_session_scope_id(adapter or "webui", base, target)


def clean_message_for_display(msg: Dict[str, Any]) -> Dict[str, Any]:
    """清理消息中的内部标签，返回干净的前端展示数据。

    清洗顺序：元数据标签（time/uid 等）与功能性标签（media_file 等）整段删除
    ——保留值只会拼出乱码前缀；其余 [k:v] 标签保留值（兼容旧语义）。

    kind 标记供前端结构化渲染：
    - tool_summary：工具执行记录 → 折叠工具卡片（附 summary 结构化条目）
    - system_notice：[系统]/[执行步骤] 等系统元消息 → 居中细条
    """
    from core.tags import etag_all, strip_functional_tags, strip_message_meta_tags

    content = str(msg.get("content", ""))
    client_id = msg.get("message_id")
    if not client_id and msg.get("role") == "user":
        client_id = next((value for key, value in etag_all(content.split("\n", 1)[0]) if key == "message_id"), "")
    # 工作区上下文注入块剥离（注入文本不在历史里重复刷屏，只留用户原文）
    from services.workspace_context import strip_workspace_context
    content = strip_workspace_context(content)
    uploads = message_uploads(content) if msg.get("role") == "user" and not msg.get("media") else {}
    content = strip_message_meta_tags(content)
    content = strip_functional_tags(content)
    # kind 判定先于通用标签剥离：结构化前缀一旦识别即锁定，
    # 避免正文中的类标签片段干扰后续清洗导致前缀丢失
    head = content.strip()
    kind: Optional[str] = None
    if head.startswith(EXECUTION_HEADER):
        kind = "tool_summary"
    elif head.startswith(("[系统]", "[执行步骤]")):
        kind = "system_notice"

    def display_tag(key: str, value: str) -> str:
        if key == "file" and value in uploads:
            return ""
        return display_reference_tag(key, value)

    content = replace_tags(content, display_tag).strip()
    result: Dict[str, Any] = {
        "role": msg.get("role", ""),
        "content": content,
    }
    if uploads:
        result["attachments"] = list(uploads.values())
    if msg.get("media"):
        media = MediaMessage.model_validate(msg["media"])
        result.update(media.model_dump())
        result["content"] = media.caption
    if kind:
        result["kind"] = kind
    if kind == "tool_summary":
        summary = parse_execution_summary(content)
        if summary is not None:
            result["summary"] = summary
    if "id" in msg:
        result["id"] = msg["id"]
    if client_id:
        result["cid"] = client_id
        if msg.get("cancelled"):
            result["delivery"] = "cancelled"
    ts_ns = msg.get("ts_ns")
    if ts_ns and isinstance(ts_ns, (int, float)) and ts_ns > 0:
        ts = ts_ns / 1e9 if ts_ns > 1e15 else ts_ns
        # ts：epoch 秒（前端时间线合排 plan/delegation 卡片用，须与消息同源）
        result["ts"] = ts
        result["timestamp"] = datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
    return result


def classify_file_type(ext: str) -> str:
    """按扩展名分类上传文件类型（image/audio/video/file）。"""
    ext = ext.lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _AUDIO_EXTS:
        return "audio"
    if ext in _VIDEO_EXTS:
        return "video"
    return "file"


def _file_ref_descs(resolved_files: List[tuple[str, bool]]) -> str:
    """内联附件引用标记（与结构化 media_path 同源）：dir→[dir:绝对路径]、
    file→[file:绝对路径]，AI 照抄路径即可调用 read_file/list_directory。"""
    return " ".join(
        tag_label("dir" if is_dir else "file", Path(fp).as_posix()) for fp, is_dir in resolved_files
    )


def resolve_media_path(file_path: str) -> str:
    """解析媒体路径：统一三根（project:/dir: 前缀 → 对应根沙箱 / 绝对与已存在
    路径 / 工作区相对路径）。项目根与工作区、目录与文件行为一致——都存在
    沙箱解析，不存在裸猜。dir: 只是语义标记（该路径是目录锚点），解析同文件。
    """
    if not file_path or file_path.startswith(("http://", "https://", "/api/")):
        return file_path
    raw = file_path
    root = "workspace"
    if file_path.startswith("project:"):
        root = "project"
        file_path = file_path[len("project:"):]
    if file_path.startswith("dir:"):  # 目录锚点语义标记（解析同文件，剥掉）
        file_path = file_path[len("dir:"):]
    # 仅绝对路径直接透传；相对路径的存在性判定以进程 cwd 为根是错误语义
    # （cwd=项目根时，项目根下同名条目会把工作区相对路径劫持成裸相对串）
    if os.path.isabs(file_path):
        return file_path
    try:
        from services.workspace import WorkspaceService
        resolved = WorkspaceService().resolve(file_path, root)
        if os.path.exists(resolved):
            return resolved
    except Exception:
        log("resolve_media_path 解析失败已忽略", "DEBUG")
    return raw


class ChatService:

    def is_ready(self) -> bool:
        return is_ready()

    async def load_history(
        self, scope_id: str = "webui:web_user", limit: int = 50,
        before_id: Optional[int] = None,
        after_id: Optional[int] = None,
    ) -> List[dict]:
        """加载指定用户的历史会话记录（scope_id 含 adapter 前缀，如 webui:web_user）。

        before_id：分页游标，仅取 id 早于该值的消息（"加载更早"向前翻页）。
        after_id：按 ID 升序补齐新增消息，不重复读取已加载正文。
        """
        rt = get_runtime()
        if rt is None:
            return []
        return await rt.data_center.sqlite.fetch_conversation_with_id(
            scope_type="user", scope_id=scope_id, limit=limit, before_id=before_id, after_id=after_id,
            include_message_id=parse_scope_id(scope_id)[0] == "webui",
        )

    async def list_chats(self, user_id: str) -> List[Dict[str, Any]]:
        """列出该用户在 webui 频道下出现过的所有 chat_id（基于消息表去重）。

        会话标题取最近一条用户消息，与历史清洗同规则剥离元数据/功能标签。
        """
        rt = get_runtime()
        if rt is None:
            return []
        sessions = await rt.data_center.sqlite.list_user_chat_sessions(
            normalize_web_scope_id(user_id)
        )
        chats: List[Dict[str, Any]] = []
        for s in sessions:
            sid = s["scope_id"]
            # scope_id 形如 "webui:web_user" 或 "webui:web_user#abc123"
            chat_id = sid.split("#", 1)[1] if "#" in sid else "default"
            title = "新会话"
            raw_content = s.get("last_user_content")
            if raw_content is not None:
                message = clean_message_for_display({"role": "user", "content": str(raw_content)})
                attachments = message.get("attachments")
                title = (message["content"] or (attachments[0]["caption"] if attachments else "(空消息)"))[:40]
            chats.append({
                "chat_id": chat_id,
                "scope_id": sid,
                "title": title,
                "last_ts": s["last_ts"],
                "message_count": s["message_count"],
            })
        return chats

    async def send_message(
        self,
        text: str,
        *,
        images: Optional[list] = None,
        media_segments: Optional[list] = None,
        user_id: str = "web_user",
        user_name: str = "用户",
        chat_id: Optional[str] = None,
        adapter_key: str = "webui",
        message_id: str = "",
        reply_reasoning: ReplyPreference | None = None,
    ) -> None:
        """通过 AgentApp 发送一条消息。

        Args:
            chat_id: 前端多会话标识；非空时写入 ``Everything.session_id``，
                参与 ``entity_scope`` 计算实现同 uid 多会话隔离。
        """
        app = get_agent_app()
        if app is None:
            raise RuntimeError("AgentApp 尚未初始化")
        await app.send_message(
            user_id=user_id,
            content=text,
            user_name=user_name,
            to_me=True,
            images=images or None,
            media_segments=media_segments or None,
            adapter_key=adapter_key,
            session_id=chat_id or "",
            message_id=message_id,
            reply_reasoning=reply_reasoning,
        )

    async def send_web_message(
        self,
        message: str,
        *,
        images: Optional[List[str]] = None,
        files: Optional[List[str]] = None,
        user_id: str = "web_user",
        user_name: str = "用户",
        chat_id: Optional[str] = None,
        workspace_context: WorkspaceContext | None = None,
        message_id: str = "",
        reply_reasoning: ReplyPreference | None = None,
    ) -> Receipt:
        """组装并发送 WebUI 聊天消息（图片/文件附件 → ImageContent/MessageSegment）。"""
        from agent.channel.schemas import MessageSegment, SegmentType
        from agent.llm.types import ImageContent

        image_contents: Optional[List[Any]] = None
        if images:
            from core.path import parse_upload_url
            image_contents = []
            for img in images:
                # 可服务 URL 反解为本地路径（URL 规则单点定义在 core.path）
                parsed = parse_upload_url(img)
                if parsed is not None:
                    local = str(UPLOAD_DIR / parsed[0] / parsed[1])
                    if Path(local).exists():
                        img = local
                if img.startswith("http"):
                    image_contents.append(ImageContent(data=img, is_url=True))
                else:
                    image_contents.append(ImageContent(data=img))

        media_segments: Optional[List[Any]] = None
        resolved_files: List[tuple] = []  # (绝对路径, 是否目录)
        if files:
            for raw_path in files:
                file_path = resolve_media_path(raw_path)
                is_dir = os.path.isdir(file_path)
                resolved_files.append((file_path, is_dir))
                if is_dir:
                    # 目录是路径锚点（内联 [dir:绝对路径] 标记，AI 经
                    # list_directory 展开），不进媒体文件管道——SegmentType
                    # 无目录类型，塞进去会以 [media_type:file] 呈现制造歧义
                    continue
                if media_segments is None:
                    media_segments = []
                ext = Path(file_path).suffix.lower()
                ftype = classify_file_type(ext)
                seg_type_map = {
                    "image": SegmentType.IMAGE,
                    "audio": SegmentType.AUDIO,
                    "video": SegmentType.VIDEO,
                    "file": SegmentType.FILE,
                }
                seg = MessageSegment(
                    type=seg_type_map.get(ftype, SegmentType.FILE),
                    file_path=file_path,
                    file_name=Path(file_path).name,
                    url=file_path if file_path.startswith("/api/") else "",
                )
                if ftype == "image":
                    if image_contents is None:
                        image_contents = []
                    image_contents.append(ImageContent(data=file_path, is_url=False))
                else:
                    media_segments.append(seg)
            if not media_segments:
                media_segments = None

        text = expand_file_references(message)
        if resolved_files:
            # 内联标记与结构化通道同源（绝对路径），AI 照抄路径即可调用工具
            file_descs = _file_ref_descs(resolved_files)
            text = text + "\n" + file_descs if text else file_descs

        # 工作区上下文注入（打开文件/选区/标签页 → 消息前缀块；历史清洗剥离）
        if workspace_context is not None:
            text = inject_workspace_context(text, workspace_context.model_dump())

        chat_id = None if chat_id == "default" else chat_id
        scope = self.scope_for_chat(chat_id or "default", user_id)
        sessions = require_runtime().data_center.sqlite.sessions if message_id else None

        async def submit() -> None:
            await self.send_message(
                text, images=image_contents, media_segments=media_segments or None,
                user_id=user_id, user_name=user_name, chat_id=chat_id, adapter_key="webui",
                message_id=message_id, reply_reasoning=reply_reasoning,
            )

        queued = Receipt(status="queued", row_id=None, turn_id="")
        if sessions is None:
            await submit()
            return queued

        async def admit() -> Receipt:
            # 回执提交与队列递交由同一个任务负责。客户端撤销等待不会留下无人递交的占位。
            body = json.dumps([message, images or [], files or [], user_name,
                               workspace_context.model_dump(mode="json") if workspace_context else None,
                               reply_reasoning.model_dump(mode="json") if reply_reasoning else None],
                              ensure_ascii=False, sort_keys=True)
            fingerprint = hashlib.sha256(body.encode()).hexdigest()
            if not await sessions.reserve(scope, message_id, fingerprint):
                return await sessions.receipt(scope, message_id)
            try:
                await submit()
            except Exception:
                await sessions.failed(scope, message_id)
                raise
            return queued

        return await finish_owned(asyncio.create_task(admit(), name="webui.admit"))

    async def receipt(self, chat_id: str, message_id: str, user_id: str) -> Receipt:
        scope = self.scope_for_chat(chat_id, user_id)
        return await require_runtime().data_center.sqlite.sessions.receipt(scope, message_id)

    async def memory_mode(self, chat_id: str, mode: MemoryMode | None = None, user_id: str = "web_user") -> MemoryMode:
        scope = self.scope_for_chat(chat_id, user_id)
        sessions = require_runtime().data_center.sqlite.sessions
        if mode is not None:
            await sessions.set_mode(scope, mode)
        return await sessions.mode(scope)

    @staticmethod
    def scope_for_chat(chat_id: str, user_id: str = "web_user") -> str:
        """chat_id → entity scope（webui 频道固定用户维度的构造规则）。"""
        return build_entity_scope("user", "webui", user_id, "" if chat_id == "default" else chat_id)

    def update_reply_preference(self, chat_id: str, model_id: str, change: ReplyPreferencePatch) -> None:
        mind = require_runtime().mind
        if change.temperature is not None:
            manager = mind.models.llm_manager
            client = manager.get_enabled_client(model_id) if manager else None
            pref = change.apply(model_id, None)
            if not client or not pref or not client.accepts_temperature(pref):
                raise ValueError("温度不可用或模型连接已变更")
        mind.reply_reasoning.patch(self.scope_for_chat(chat_id), model_id, change)

    def update_reply_reasoning(self, chat_id: str, model_id: str, effort: str | None) -> None:
        self.update_reply_preference(chat_id, model_id, ReplyPreferencePatch(effort=effort))

    async def work_history(self, chat_id: str) -> list[dict[str, Any]]:
        """按原 Web 会话读取最近的工作回执，不影响活动流和消息已读状态。"""
        from agent.memory.note_references import Reference
        from agent.storage.work_history import HISTORY_DEPTH, WorkCoverage, bounded_text

        rt = get_runtime()
        if rt is None:
            raise RuntimeError("会话存储尚未就绪")
        scope = self.scope_for_chat(chat_id)
        rows = await rt.data_center.sqlite.recent_work(scope, HISTORY_DEPTH)
        return [{"row_id": row.row_id, "timestamp": row.ts_ns / 1e9, "coverage": row.coverage,
                 "summary": bounded_text(row.summary, 16_384 // len(rows)),
                 "request": row.request, "follow_up": row.follow_up,
                 **({"reference": Reference("work", (scope, str(row.row_id), str(row.ts_ns))).key}
                    if row.coverage != WorkCoverage.SUMMARY else {})} for row in rows]

    async def cancel_plan(self, chat_id: str, plan_id: str) -> bool:
        """取消计划：标记 cancelled + interrupt scope + 发射事件。

        状态机逻辑由 ``agent.planning.tracker.cancel_plan`` 统一实现，
        本方法只做参数组装（chat_id → scope）。
        """
        from agent.planning import tracker as plan_tracker
        scope = self.scope_for_chat(chat_id)
        return await plan_tracker.cancel_plan(scope, plan_id, reason="用户取消")

    async def interrupt_chat(self, chat_id: str, message_id: str = "", user_id: str = "web_user") -> Dict[str, Any]:
        """中断当前回复与所属后台工作；取消结果不自动唤醒新回复。"""
        rt = get_runtime()
        if rt is None:
            return {"status": "error", "error": "runtime 未就绪"}
        from agent.execution_control import stop_execution

        scope = self.scope_for_chat(chat_id, user_id)
        run_id = "" if message_id else rt.mind.interrupts.run_for_scope(scope)
        if not run_id:
            receipt = await rt.data_center.sqlite.sessions.cancel_queued(scope, message_id)
            if receipt["status"] == "cancelled":
                if receipt["row_id"] is not None and (pfc := getattr(rt.mind, "pfc", None)) is not None:
                    pfc.discard_input(scope, receipt["row_id"])
                return {"status": "ok", "cancelled_input": True}
            if receipt["status"] == "ambiguous":
                return {"status": "error", "error": "有多条排队消息，请指定消息编号"}
            if receipt["status"] != "running" or not receipt["turn_id"]:
                return {"status": "idle"}
            run_id = receipt["turn_id"]
        return await stop_execution(rt.mind, rt.delegation_manager, scope=scope, run_id=run_id,
                                    current_turn_only=True, reason="用户点击停止生成")

    # ------------------------------------------------------------------
    # 换向折叠（web 域会话分支：弃置路径折叠出上下文，DB 保留可恢复）
    # ------------------------------------------------------------------

    @staticmethod
    def _render_fold_material(rows: List[Dict[str, Any]]) -> str:
        """渲染摘要素材：role 前缀 + 内部标签剥离 + 单条/总量截断。"""
        parts: List[str] = []
        total = 0
        for row in rows:
            text = replace_tags(str(row.get("content") or ""), lambda _key, _value: "").strip()
            if not text:
                continue
            text = text[:300]
            if total + len(text) > 6000:
                parts.append("…（后续消息略）")
                break
            parts.append(f"{row.get('role', '?')}: {text}")
            total += len(text)
        return "\n".join(parts)

    async def fold_conversation(self, *, scope_id: str, from_message_id: int) -> Dict[str, Any]:
        """换向折叠：from_message_id 之后的全部消息折叠出上下文。

        折叠段以 id 区间落库（from 不含、to 含），装配上下文时原位替换为
        一条含摘要的标记消息；消息本体不删，随时可经 restore_conversation_fold
        恢复。ValueError 抛出让路由层映射 400（参数/状态不满足）。
        """
        rt = get_runtime()
        if rt is None or not is_ready():
            raise RuntimeError("服务尚未就绪")
        scope = normalize_web_scope_id(scope_id)
        sqlite = rt.data_center.sqlite
        foldable = await sqlite.redirect_material("user", scope, from_message_id)

        summary = ""
        material = self._render_fold_material(foldable)
        if material:
            prompt = (
                f"以下对话片段（{len(foldable)} 条消息）是用户决定放弃的方向"
                "（用户从更早的一条消息处换了思路）。用不超过 120 字概括："
                "当时在尝试什么、进行到哪一步。只输出概括本身，不要评价。\n\n" + material
            )
            try:
                summary = (await rt.mind.model_invoker.summarize_text(prompt)).strip()
            except Exception as exc:
                log(f"换向折叠摘要生成失败，降级确定性摘要: {exc}", "DEBUG", tag="聊天")
        if not summary:
            first = replace_tags(str(foldable[0].get("content") or ""), lambda _key, _value: "").strip()
            summary = f"共 {len(foldable)} 条消息；起始：{first[:80] or '（无文本）'}"

        fold_id = await sqlite.create_conversation_fold(
            scope_type="user", scope_id=scope,
            from_msg_id=int(from_message_id), to_msg_id=foldable[-1]["id"],
            summary=summary, folded_count=len(foldable), expected=foldable,
        )
        log(f"会话 {scope} 换向折叠 #{fold_id}：{len(foldable)} 条消息", tag="聊天")
        from agent.context.prefix_guard import note_scope_legal_break
        note_scope_legal_break("user", scope, "refold")
        return {"fold_id": fold_id, "folded_count": len(foldable), "summary": summary}

    async def restore_conversation_fold(self, fold_id: int) -> bool:
        """恢复折叠段：消息重新进入上下文。"""
        rt = get_runtime()
        if rt is None or not is_ready():
            raise RuntimeError("服务尚未就绪")
        sqlite = rt.data_center.sqlite
        fold = await sqlite.fetch_conversation_fold(fold_id)
        if fold is None:
            return False
        ok = await sqlite.deactivate_conversation_fold(fold_id)
        if ok:
            from agent.context.prefix_guard import note_scope_legal_break
            note_scope_legal_break(fold["scope_type"], fold["scope_id"], "refold")
        return ok

    async def list_conversation_folds(self, *, scope_id: str) -> List[Dict[str, Any]]:
        """列出该会话生效中的折叠段（前端折叠 chip 渲染数据源）。"""
        rt = get_runtime()
        if rt is None or not is_ready():
            return []
        scope = normalize_web_scope_id(scope_id)
        return await rt.data_center.sqlite.list_conversation_folds("user", scope)

    def list_delegations(self, chat_id: str) -> List[Dict[str, Any]]:
        """列出该会话运行中的子代理委托。"""
        from services.delegation import DelegationService
        return DelegationService().running_for_scope(self.scope_for_chat(chat_id))

    def cancel_delegation(self, delegation_id: str) -> Optional[bool]:
        """取消运行中的子代理委托。

        Returns:
            True/False 表示取消结果；None 表示 runtime 未就绪。
        """
        from services.delegation import DelegationService
        return DelegationService().cancel(delegation_id)

    def register_output(self, output: Any, adapter_key: str = "webui") -> None:
        """将一个轻量频道注册到 ChannelManager。"""
        rt = get_runtime()
        if rt is None:
            raise RuntimeError("AgentRuntime 尚未初始化")
        if hasattr(output, "channel_id"):
            from agent.channel import get_channel_manager
            cm = get_channel_manager()
            if output.channel_id not in cm.list_channels():
                cm.register_lightweight(output)

    @staticmethod
    def get_bot_name() -> str:
        """从人设配置读取 bot 名称。"""
        try:
            from agent.config import get_config_provider
            data = get_config_provider().get_persona_config()
            if data.get("name"):
                return data["name"]
            # 启发式兜底：在人设文本行中查找"名称"字样，取其后的内容作为 bot 名。
            # 该解析依赖人设文本的自然语言书写格式，较为脆弱——任意一步匹配
            # 失败都会落到默认名 "Bot"，不影响主流程。
            for line in data.get("personality", []):
                if "名称" in line:
                    for sep in ("：", ":"):
                        if sep in line:
                            parts = line.split(sep)
                            for i, pt in enumerate(parts):
                                if "名称" in pt and i + 1 < len(parts):
                                    name = parts[i + 1].split(",")[0].split("，")[0].strip()
                                    if name:
                                        return name
        except Exception as e:
            log(f"获取 bot 名称失败: {e}", "DEBUG")
        return "Bot"
