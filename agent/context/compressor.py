"""上下文压缩管线。

自动检测上下文溢出风险，智能压缩中间轮次，保留关键信息，延长对话寿命：

- 溢出检测：取上轮真实输入占用（口径归一的 total_input_tokens，含缓存读/写）
  与当前本地估算的较大值；估算覆盖可见及加密推理载体
  （tiktoken cl100k_base 真实分词，缺失/异常时回退 chars/4）；
  阈值 = (context_length - max_output) × threshold_percent（小窗口退化 0.85）
- 压缩策略：保头（system 层 + 首轮）保尾（最近 N 条），中间轮次由 LLM 生成结构化摘要
- 用户原话保护：中间段带到达元数据标签的真 user 消息原文保留不压（参考
  Mini-Agent），摘要有损二次转述不适用于用户的承诺/偏好/情感表达；
  机器生成的 user 角色消息（proactive 指令/prefill 修复的独白）仍随摘要压缩
- 关键信息保护：未完成任务、用户偏好、关键实体/记忆 ID、重要决定
- 压缩反馈：注入元消息告知 AI "以下是之前对话的摘要"
- 压缩后使 Prompt 层缓存失效（volatile 层内容已变化）

Model Experience:
- 模型看到什么：待回复原文不截断，已处理长文保留带行号的首尾摘录。自动折叠或摘要由容量阈值触发；容量充足且未请求手动压缩时保留已呈现的原文。
- token 影响：接近阈值时每次回复可提前调用一次摘要模型；只在实际采用后缩短输入。
- 缓存影响：容量充足时不因调用次数改写工具链前缀；完整压缩仍登记合法断裂。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from weakref import WeakValueDictionary

from agent.context.message_schema import is_genuine_user_message
from agent.context.ports import CompressionHost
from core.log import log
from core.tool_results import extract_error_text

_CHARS_PER_TOKEN = 4
_TOKENS_PER_MESSAGE = 4  # 每条消息的结构开销（参考 Mini-Agent / OpenAI 计数惯例）
_TOKENS_PER_TOOL = 3  # 工具 schema 的函数/分隔结构开销
_SMALL_WINDOW_TOKENS = 32_000
_SMALL_WINDOW_FALLBACK_RATIO = 0.85

# tiktoken 惰性加载（模块级缓存；缺失或初始化失败时回退 chars/4 估算）
_TIKTOKEN_ENC: Any = None
_TIKTOKEN_TRIED: bool = False


def _get_tiktoken_encoding() -> Any:
    """取 cl100k_base 编码器（惰性加载，失败返回 None 走字符估算兜底）。"""
    global _TIKTOKEN_ENC, _TIKTOKEN_TRIED
    if _TIKTOKEN_TRIED:
        return _TIKTOKEN_ENC
    _TIKTOKEN_TRIED = True
    try:
        import tiktoken
        _TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")
    except Exception:
        _TIKTOKEN_ENC = None
    return _TIKTOKEN_ENC


@dataclass
class CompressionConfig:
    """压缩配置。"""

    enabled: bool = True
    threshold_percent: float = 0.75
    protect_first_n: int = 2
    protect_last_n: int = 10
    summary_max_chars: int = 2000
    min_compressible: int = 8
    # 尾部保留完整原文的最新工具结果条数（更早的折叠为单行摘要）
    tool_result_fold_keep: int = 4
    # 压缩时保留中间段 user 消息原文（用户承诺/偏好不经摘要有损转述）
    keep_user_messages: bool = True
    # 保留的 user 消息单条字符上限（0 = 不截断；防超大粘贴常驻上下文）
    user_max_chars: int = 2000
    # Microcompact：容量达到压缩阈值后，工具链还需达到此条数才清理（0=关闭）
    microcompact_chain_threshold: int = 40
    # Microcompact 保留的最新工具结果条数
    microcompact_keep_recent: int = 6
    # 连续压缩失败熔断次数
    max_consecutive_failures: int = 3
    # 前缀复用摘要：摘要调用复用主对话前缀（system+tools+消息）以命中 KV 缓存
    prefix_reuse: bool = True
    prepare_ahead: bool = True

    @classmethod
    def from_config_manager(cls) -> "CompressionConfig":
        from core.config import get_config_bool, get_config_float, get_config_int
        return cls(
            enabled=get_config_bool("compression_enabled", True),
            threshold_percent=get_config_float("compression_threshold_percent", 0.75),
            protect_first_n=get_config_int("compression_protect_first_n", 2),
            protect_last_n=get_config_int("compression_protect_last_n", 10),
            summary_max_chars=get_config_int("compression_summary_max_chars", 2000),
            tool_result_fold_keep=get_config_int("compression_tool_fold_keep", 4),
            keep_user_messages=get_config_bool("compression_keep_user_messages", True),
            user_max_chars=get_config_int("compression_user_max_chars", 2000),
            microcompact_chain_threshold=get_config_int("compression_microcompact_threshold", 40),
            microcompact_keep_recent=get_config_int("compression_microcompact_keep", 6),
            prepare_ahead=get_config_bool("compression_prepare_ahead", True),
            prefix_reuse=get_config_bool("compression_prefix_reuse", True),
        )


@dataclass
class CompressionMetrics:
    """压缩指标（供可观测性使用）。"""

    total_compressions: int = 0
    last_before_tokens: int = 0
    last_after_tokens: int = 0
    last_ratio: float = 0.0
    last_at: float = 0.0
    failures: int = 0
    prepared_started: int = 0
    prepared_adopted: int = 0
    prepared_ms: int = 0
    prepared_input_estimate: int = 0
    prepared_dropped: dict[str, int] = field(default_factory=dict)

    def record(self, before: int, after: int) -> None:
        self.total_compressions += 1
        self.last_before_tokens = before
        self.last_after_tokens = after
        self.last_ratio = round(after / before, 3) if before else 0.0
        self.last_at = time.time()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_compressions": self.total_compressions,
            "last_before_tokens": self.last_before_tokens,
            "last_after_tokens": self.last_after_tokens,
            "last_ratio": self.last_ratio,
            "last_at": self.last_at,
            "failures": self.failures,
            "prepared_started": self.prepared_started,
            "prepared_adopted": self.prepared_adopted,
            "prepared_ms": self.prepared_ms,
            "prepared_input_estimate": self.prepared_input_estimate,
            "prepared_dropped": dict(self.prepared_dropped),
        }


_SUMMARY_PROMPT = """请将以下对话片段压缩为结构化摘要。必须保留：
1. 未完成的任务、计划与待办事项
2. 用户明确表达的偏好与要求
3. 关键实体（人名、用户ID、群组ID）与记忆 ID
4. 重要的决定、结论与事实
5. 最近使用的工具及其关键结果
{focus_directive}{previous_block}
要求：分点列出，简洁准确，不超过 {max_chars} 字。直接输出摘要内容，不要额外解释。

[待压缩对话]
{conversation}"""

# 前缀复用摘要指令：作为"最后一条 user 消息"追加在主对话前缀之后，
# 使摘要调用成为上一次真实请求的字节级前缀扩展，复用供应商 KV 缓存
# （对齐 dsh compaction-basic/summarizer 的 COMPACTION_INSTRUCTION 设计）。
# 与 _SUMMARY_PROMPT 的区别：不带 {conversation} 占位（对话原文已在前缀中），
# 指令文案引导模型压缩"上方对话"而非内联文本块。
_SUMMARY_DIRECTIVE = """请将上方对话片段压缩为结构化摘要。必须保留：
1. 未完成的任务、计划与待办事项
2. 用户明确表达的偏好与要求
3. 关键实体（人名、用户ID、群组ID）与记忆 ID
4. 重要的决定、结论与事实
5. 最近使用的工具及其关键结果
{focus_directive}{previous_block}
要求：分点列出，简洁准确，不超过 {max_chars} 字。直接输出摘要内容，不要额外解释，不要调用任何工具。"""

_FOCUS_DIRECTIVE = (
    "\n【压缩焦点】本次压缩由你主动发起，焦点主题：「{focus_topic}」。"
    "与该主题相关的信息必须完整保留（可超出常规详略标准），"
    "与主题无关的例行对话可从简概括。\n"
)

_PREVIOUS_SUMMARY_BLOCK = (
    "\n【前次摘要】以下是更早对话的既有摘要，请将其与本次片段合并为一份完整摘要"
    "（迭代更新：仍然有效的信息保留，过时的状态以新内容为准）：\n{previous_summary}\n"
)

# 压缩反馈消息的内容前缀：识别前次摘要（迭代压缩时提取，避免"摘要的摘要"）
_COMPRESSION_FEEDBACK_PREFIX = "[上下文压缩]"

# 文件操作工具 → 参数名（清单提取的源；模型发起调用的 tool_calls 记录在工作链）
_FILE_LIST_TOOLS = {
    "read_file": ("file_path",), "write_file": ("file_path",),
    "edit_file": ("file_path",), "append_file": ("file_path",),
    "delete_file": ("file_path",), "move_file": ("src", "dst"),
    "copy_file": ("src", "dst"),
}

# 文件清单单条目数上限（超出时仅保留最近 N 条；清单是事实面不是全文索引）
_FILE_LIST_MAX_ENTRIES = 30


def _extract_file_operations(messages: List[Dict]) -> Dict[str, List[str]]:
    """从中间段消息提取"读过/改过"的文件清单（确定性规则，不经 LLM）。

    源是 assistant 消息的 tool_calls（工作链的事实面），按工具名归并
    （read 类 vs write/edit/delete 类）。跨多次压缩时每次只提取本批
    新压缩的中间段——清单在摘要反馈消息中以独立 [已操作文件] 行
    累积追加（见 compress_messages 重组段），形成单调增长的事实链，
    不随摘要文本的有损转述衰减。
    """
    reads: List[str] = []
    writes: List[str] = []
    seen_read: set = set()
    seen_write: set = set()
    for msg in messages:
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = fn.get("name", "")
            if name not in _FILE_LIST_TOOLS:
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            for arg_key in _FILE_LIST_TOOLS[name]:
                path = args.get(arg_key)
                if not isinstance(path, str) or not path:
                    continue
                if name.startswith(("write_", "edit_", "append_", "delete_", "move_", "copy_")):
                    if path not in seen_write:
                        seen_write.add(path)
                        writes.append(path)
                else:
                    if path not in seen_read:
                        seen_read.add(path)
                        reads.append(path)
    return {"read": reads, "written": writes}


def _render_file_list_message(file_ops: Dict[str, List[str]]) -> str:
    """把文件清单渲染为摘要区消息（无内容返回空串，不产生空消息）。

    清单行格式：
        [已操作文件] 读: a.py, b.py | 写: c.md, d.json
    下次压缩时经 _extract_file_operations_from_summary 从摘要文本回读，
    与本批新提取的清单合并（单调增长的事实链）。
    """
    parts: List[str] = []
    if file_ops["read"]:
        parts.append("读: " + ", ".join(file_ops["read"][-_FILE_LIST_MAX_ENTRIES:]))
    if file_ops["written"]:
        parts.append("写: " + ", ".join(file_ops["written"][-_FILE_LIST_MAX_ENTRIES:]))
    if not parts:
        return ""
    return "[已操作文件] " + " | ".join(parts)


def _extract_file_operations_from_summary(summary_text: str) -> Dict[str, List[str]]:
    """从摘要文本回读既有的文件清单行（_render_file_list_message 的逆变换）。

    摘要消息多轮压缩时被原样携带（见 _extract_previous_summary 的提取逻辑），
    清单行随之迁移到下一次摘要输入——回读合并使清单在压缩链上单调累积。
    未命中清单行时返回空集（旧摘要无清单字段的向前兼容）。
    """
    result: Dict[str, List[str]] = {"read": [], "written": []}
    match = re.search(r"\[已操作文件\]\s*读:\s*(.+?)(?:\s*\|\s*写:\s*(.+))?$", summary_text, re.M)
    if match:
        for key, group in (("read", 1), ("written", 2)):
            text = match.group(group)
            if text:
                result[key] = [p.strip() for p in text.split(",") if p.strip()]
    return result


def _merge_list(existing: List[str], new: List[str]) -> List[str]:
    """合并两个清单（保序去重，后出现的排后）。"""
    seen = set(existing)
    merged = list(existing)
    for item in new:
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


class _RewriteOutcome(NamedTuple):
    """单类原地清理的结果：清除条数与最早重写位置（无重写为 None）。

    最早重写位置供重复提示折叠搭便车——该位置之前的消息字节未动，
    供应商前缀缓存仍然有效；之后本轮必然重编码，移除消息零增量成本。
    """

    cleared: int
    first_index: Optional[int]


class ContextCompressor:
    """上下文压缩器：检测溢出并压缩中间轮次。"""

    def __init__(self, model: CompressionHost, config: Optional[CompressionConfig] = None) -> None:
        self._model = model
        # 显式注入（测试）时固化；默认 None 时 config 属性每次访问动态读取，
        # 配置中心保存即热生效，无需重启
        self._config_override = config
        self.metrics = CompressionMetrics()
        # 手动压缩请求（compress_context 工具设置，think_loop 消费）
        # scope → focus_topic（空串表示无焦点全量压缩）
        self._manual_requests: Dict[str, str] = {}
        # per-scope 压缩锁：同一 scope 的压缩串行，其他 scope 互不阻塞
        self._scope_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # 连续失败熔断（连续 3 次失败后停止尝试）
        self._failures: OrderedDict[str, tuple[int, float]] = OrderedDict()

    @property
    def config(self) -> CompressionConfig:
        """当前生效配置：注入值优先，否则从配置中心热读。"""
        return self._config_override or CompressionConfig.from_config_manager()

    @config.setter
    def config(self, value: CompressionConfig) -> None:
        self._config_override = value

    # 可 microcompact 清理的只读工具
    _MICROCOMPACTABLE_TOOLS = frozenset({
        "read_file", "search_files", "list_directory", "file_info",
        "web_fetch", "web_search",
        "extract_page_links", "recall", "get_conversation",
    })
    _MICROCOMPACT_PLACEHOLDER = "[旧读取结果已折叠] 此调用已执行；原参数与调用标识保留，需要最新数据时可再次读取。"

    # token 估算结果缓存（内容哈希 → token 数），进程内共享。
    # OrderedDict LRU 逐条淘汰（悬崖式全清会造成下一轮全上下文重编码突发；
    # 键存哈希而非全文，避免大内容驻留内存）
    _token_est_cache: "OrderedDict[str, int]" = OrderedDict()

    def microcompact(self, tool_chain: List[Dict]) -> int:
        """清理工具链中较早的只读工具结果为占位符（microCompact）。

        调用方确认容量达到压缩阈值后，在完整压缩之前先做轻量清理：只读工具的旧结果
        （文件读取、检索等）正文替换为执行回执，
        避免触发更重 LLM 摘要压缩。返回清理条数。

        两类原地重写（结果清理/图片折叠）必须先于重复提示折叠执行：
        折叠会移除消息使链内索引失效，只能收尾，且以本轮最早重写位置
        为边界搭便车（见 _collapse_dup_hints）。
        """
        threshold = self.config.microcompact_chain_threshold
        if threshold <= 0 or len(tool_chain) < threshold:
            return 0
        tool_results = self._clear_stale_tool_results(tool_chain)
        image_folds = self._clear_stale_image_blocks(tool_chain)
        rewrite_heads = [r.first_index for r in (tool_results, image_folds) if r.first_index is not None]
        cleared = tool_results.cleared + image_folds.cleared
        cleared += self._collapse_dup_hints(
            tool_chain,
            min(rewrite_heads) if rewrite_heads else None,
        )
        if cleared:
            log(f"Microcompact: 清理 {cleared} 条旧结果/历史图片块/搭便车重复提示", "DEBUG", tag="压缩")
        return cleared

    def _clear_stale_tool_results(self, tool_chain: List[Dict]) -> _RewriteOutcome:
        """把较早的只读工具结果替换为占位符（保留最新 keep_recent 条）。"""
        # 定位 role=tool 消息，保留最新 keep_recent 条不动
        tool_msg_indexes = [
            i for i, m in enumerate(tool_chain) if m.get("role") == "tool"
        ]
        keep = self.config.microcompact_keep_recent
        clearable = tool_msg_indexes[:-keep] if len(tool_msg_indexes) > keep else []
        # 建立 tool_call_id → 工具名映射（向前找 assistant 的 tool_calls）
        call_names: Dict[str, str] = {}
        for m in tool_chain:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                for tc in m["tool_calls"]:
                    if isinstance(tc, dict) and tc.get("id"):
                        call_names[tc["id"]] = (tc.get("function") or {}).get("name", "")
        cleared = 0
        first_index: Optional[int] = None
        for i in clearable:
            msg = tool_chain[i]
            name = call_names.get(msg.get("tool_call_id", ""), "")
            if name not in self._MICROCOMPACTABLE_TOOLS:
                continue
            content = msg.get("content")
            if isinstance(content, str) and (extract_error_text(content) or "<persisted-output>" in content):
                continue
            if isinstance(content, str) and len(content) > 200 \
                    and content != self._MICROCOMPACT_PLACEHOLDER:
                tool_chain[i] = {**msg, "content": self._MICROCOMPACT_PLACEHOLDER}
                cleared += 1
                if first_index is None:
                    first_index = i
        return _RewriteOutcome(cleared, first_index)

    def _collapse_dup_hints(self, tool_chain: List[Dict], first_rewrite: Optional[int]) -> int:
        """折叠 first_rewrite 之后内容相同的重复 system 提示（仅保留最新一条全文）。

        多轮会话中每轮追加的引导提示（如"工具结果仅你可见"）内容相同，
        旧副本对 AI 无增量信息；但移除链中消息会使供应商前缀缓存从被删
        位置起整体失效——为省百字符级副本以全价重编码其后整段（Anthropic
        线还要付 1.25× 缓存重写）是纯亏的交换。因此折叠只发生在
        first_rewrite（本轮结果清理/图片折叠的最早重写位置）之后的区域：
        那段本轮必然重编码，删除零增量成本。无重写（None）时不动链；
        边界之前保留的副本按缓存读价驻留，由完整压缩收编。
        与工具结果/图片块的占位符折叠不同：system 提示是独立消息、不参与
        tool_call 配对，移除不破坏任何结构约束（中途 system 角色在发送边界
        由 normalize_roles 归一为 user，无协议风险）。
        """
        if first_rewrite is None:
            return 0
        # 每种内容仅保留 first_rewrite 之后最后出现的下标
        last_index: Dict[str, int] = {}
        for i, m in enumerate(tool_chain):
            if m.get("role") == "system" and i > first_rewrite:
                content = m.get("content")
                if isinstance(content, str) and content:
                    last_index[content] = i
        # 就地过滤（保持列表对象身份，ctx.tool_chain 的持有方无感知）；
        # first_rewrite 及之前的副本一律保留——删除会把本轮缓存失效区
        # 向前扩大到原本字节稳定的前缀段
        kept = [
            m
            for i, m in enumerate(tool_chain)
            if m.get("role") != "system"
            or i <= first_rewrite
            or not isinstance(m.get("content"), str)
            or not m.get("content")
            or last_index.get(m["content"]) == i
        ]
        collapsed = len(tool_chain) - len(kept)
        if collapsed:
            tool_chain[:] = kept
        return collapsed

    _IMAGE_BLOCK_PLACEHOLDER = (
        "[历史图片块已折叠] 该图片已在前文加载过；消息中的 [media_path:...] "
        "标签仍指向本地文件，确需重看时用 recognize_image/read_file 重新读取"
    )

    def _clear_stale_image_blocks(self, tool_chain: List[Dict]) -> _RewriteOutcome:
        """折叠链中非最新的图片 base64 块（保留最新一条含图消息不动）。

        视觉模型下图片以 base64 content block 驻留工具链（单张可达数百 KB
        文本），之后每一轮 LLM 调用都全量重发。旧轮次的图片通常已完成讨论，
        折叠为文本占位（media_path 标签仍在文本块中，可按需重读文件）。
        """
        image_msg_indexes: List[int] = []
        for i, m in enumerate(tool_chain):
            content = m.get("content")
            if (
                m.get("role") == "user"
                and isinstance(content, list)
                and any(
                    isinstance(b, dict) and b.get("type") == "image_url"
                    for b in content
                )
            ):
                image_msg_indexes.append(i)
        cleared = 0
        first_index: Optional[int] = None
        for i in image_msg_indexes[:-1]:
            msg = tool_chain[i]
            new_blocks: List[Dict] = []
            replaced = False
            for block in msg["content"]:
                if isinstance(block, dict) and block.get("type") == "image_url":
                    if not replaced:
                        new_blocks.append({
                            "type": "text",
                            "text": self._IMAGE_BLOCK_PLACEHOLDER,
                        })
                        replaced = True
                    cleared += 1
                else:
                    new_blocks.append(block)
            if replaced:
                tool_chain[i] = {**msg, "content": new_blocks}
                if first_index is None:
                    first_index = i
        return _RewriteOutcome(cleared, first_index)

    def _cooling_down(self, scope: str) -> bool:
        return self._failures.get(scope, (0, 0.0))[1] > time.monotonic()

    def _record_compress_result(self, success: bool, scope: str = "") -> None:
        """只对当前会话退避，冷却后允许下一次尝试。"""
        count, _ = self._failures.pop(scope, (0, 0.0))
        if success:
            return
        count += 1
        retry = 0.0
        if count >= self.config.max_consecutive_failures:
            retry = time.monotonic() + 60
            log(f"会话 {scope} 压缩连续失败 {count} 次，暂停 60 秒", "WARNING", tag="压缩")
        self._failures[scope] = count, retry
        if len(self._failures) > 256:
            self._failures.popitem(last=False)

    # ------------------------------------------------------------------
    # 溢出检测
    # ------------------------------------------------------------------

    def threshold_tokens(self) -> int:
        """计算压缩触发阈值（输出预留从窗口扣除，小窗口退化 85%）。"""
        context_length = self._model.get_context_length()
        if context_length <= 0:
            return 0
        output_budget = self._model.get_max_output()
        effective = context_length - min(output_budget, context_length // 4)
        threshold = int(effective * self.config.threshold_percent)
        if context_length <= _SMALL_WINDOW_TOKENS and threshold >= effective * 0.9:
            return int(effective * _SMALL_WINDOW_FALLBACK_RATIO)
        return threshold

    # token 估算缓存：内容哈希 → token 数（重复内容查找 O(1)）。
    # 思维循环每轮对全上下文估算，缓存使命中消息免于重复 tiktoken 编码。
    _TOKEN_EST_CACHE_MAX = 2048

    @staticmethod
    def _encode_part(enc: Any, part: str, cache: "OrderedDict[str, int]") -> int:
        key = hashlib.sha1(part.encode("utf-8", errors="replace")).hexdigest()
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            return cached
        count = len(enc.encode(part))
        cache[key] = count
        cache.move_to_end(key)
        while len(cache) > ContextCompressor._TOKEN_EST_CACHE_MAX:
            cache.popitem(last=False)
        return count

    @staticmethod
    def estimate_tokens(messages: List[Dict]) -> int:
        """估算消息列表的 token 数（tiktoken cl100k_base 优先，chars/4 兜底）。

        chars/4 对中文严重低估（中文约 1 字 ≈ 1~1.5 token），
        会导致压缩触发过晚、撞上 provider 溢出走紧急压缩；
        cl100k_base 与主流模型分词接近，估算偏差显著更小。
        每条消息加计固定结构开销（角色/分隔符等）。
        多模态块（图片/音频/视频）按字节启发式单独估算（`_estimate_media_block`），
        不再计 0——多图会话此前会被严重低估，压缩触发系统性偏晚。
        相同内容字符串/媒体块的估算结果按进程内缓存复用（思考循环每轮全量估算场景）。

        """
        parts: List[str] = []
        media_tokens = 0
        total_chars = 0
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        parts.append(str(part.get("text", "")))
                    else:
                        media_tokens += ContextCompressor._estimate_media_block(part)
            for tc in msg.get("tool_calls") or []:
                try:
                    parts.append(json.dumps(tc, ensure_ascii=False))
                except (TypeError, ValueError):
                    log("estimate_tokens 异常已忽略", "DEBUG")
            # 同一段思考可能同时出现在两种协议载体；只取较大的文本量。
            reasoning_variants: List[List[str]] = []
            details = msg.get("reasoning_details") or []
            if isinstance(details, list):
                reasoning_variants.append([
                    detail["text"] for detail in details
                    if isinstance(detail, dict) and isinstance(detail.get("text"), str)
                ])
                media_tokens += sum(
                    len(detail["data"]) // _CHARS_PER_TOKEN for detail in details
                    if isinstance(detail, dict) and detail.get("type") == "reasoning.encrypted"
                    and isinstance(detail.get("data"), str)
                )
            blocks = msg.get("thinking_blocks") or []
            if isinstance(blocks, list):
                reasoning_variants.append([
                    block["thinking"] for block in blocks
                    if isinstance(block, dict) and isinstance(block.get("thinking"), str)
                ])
                media_tokens += sum(
                    len(block["data"]) // _CHARS_PER_TOKEN for block in blocks
                    if isinstance(block, dict) and block.get("type") == "redacted_thinking"
                    and isinstance(block.get("data"), str)
                )
            if reasoning_variants:
                parts.extend(max(reasoning_variants, key=lambda variant: sum(map(len, variant))))
            output = msg.get("responses_output") or []
            if isinstance(output, list):
                for item in output:
                    if isinstance(item, dict) and item.get("type") == "reasoning":
                        encrypted = item.get("encrypted_content")
                        if isinstance(encrypted, str):
                            media_tokens += len(encrypted) // _CHARS_PER_TOKEN
        total_chars = sum(len(p) for p in parts)
        enc = _get_tiktoken_encoding()
        if enc is not None:
            try:
                cache = ContextCompressor._token_est_cache
                return (
                    sum(ContextCompressor._encode_part(enc, p, cache) for p in parts)
                    + _TOKENS_PER_MESSAGE * len(messages)
                    + media_tokens
                )
            except Exception:
                pass  # 编码异常（如特殊 token 序列）回退字符估算
        return total_chars // _CHARS_PER_TOKEN + media_tokens

    @staticmethod
    def estimate_tool_tokens(tools: Optional[List[Dict]]) -> int:
        """估算工具 schema 的 token 数，不修改工具定义或模型请求。

        快照与容量诊断需要按请求口径覆盖工具 schema；工具 schema 不属于
        messages，因此不能复用 ``estimate_tokens`` 的消息结构开销。
        """
        return sum(ContextCompressor.tool_token_costs(tools))

    @staticmethod
    def tool_token_costs(tools: Optional[List[Dict]]) -> list[int]:
        """按请求顺序分摊工具开销，字符估算法的余数累积到下一项。"""
        parts: List[str] = []
        for tool in tools or []:
            try:
                part = json.dumps(tool, ensure_ascii=False, sort_keys=True, default=str)
            except (TypeError, ValueError):
                part = str(tool)
            parts.append(part)
        enc = _get_tiktoken_encoding()
        if enc is not None:
            try:
                cache = ContextCompressor._token_est_cache
                return [ContextCompressor._encode_part(enc, part, cache) + _TOKENS_PER_TOOL for part in parts]
            except Exception as exc:
                log(f"工具分词回退字符估算: {exc}", "DEBUG")
        costs = []
        remainder = 0
        for part in parts:
            tokens, remainder = divmod(len(part) + remainder, _CHARS_PER_TOKEN)
            costs.append(tokens + _TOKENS_PER_TOOL)
        return costs

    @staticmethod
    def estimate_request_tokens(
            messages: List[Dict], tools: Optional[List[Dict]] = None,
    ) -> int:
        """估算一次模型请求的输入 token（消息 + 工具 schema）。"""
        return ContextCompressor.estimate_tokens(messages) + ContextCompressor.estimate_tool_tokens(tools)

    # 多模态块 token 估算常数（启发式，不求精确只求不再计 0）：
    # 图片经 optimize_for_vision 统一压缩到 ≤1568px / ≤1MB，
    # 按主流视觉模型 tile 计价约 1.1~1.6K tokens/张
    _IMAGE_BLOCK_BASE_TOKENS = 400     # 小图/图标下限
    _IMAGE_BLOCK_TOKENS_PER_KB = 1.1   # 压缩后约 1.1 token/KB
    _IMAGE_BLOCK_MAX_TOKENS = 2000     # 单图上限
    _MEDIA_BLOCK_MIN_TOKENS = 400      # 音频/视频等其他媒体块
    _MEDIA_BLOCK_MAX_TOKENS = 8000

    @staticmethod
    def _estimate_media_block(part: Dict) -> int:
        """估算单个多模态 content block 的 token 数（按内容哈希缓存）。

        data URL 按解码后字节数估算；远程 URL 无尺寸信息按典型值。
        同一图片块在回复内逐轮重发，缓存使其免于重复计算。
        缓存键带 "media:" 域前缀，与文本 part 的估算键空间隔离（URL 字符串
        同时以文本消息与图片块出现时不会碰撞）。兼容 OpenAI 形态
        （image_url/input_audio/video_url）与 Anthropic 形态（source 块）。
        """
        payload = (
            part.get("image_url") or part.get("input_audio") or part.get("video_url")
            or part.get("source")
        )
        if isinstance(payload, dict):
            data = str(payload.get("url") or payload.get("data") or "")
            media_type = str(payload.get("media_type") or "")
        else:
            data = str(payload or "")
            media_type = ""
        is_image = part.get("type") in ("image_url", "image")
        if not data:
            return 1100 if is_image else ContextCompressor._MEDIA_BLOCK_MIN_TOKENS
        cache = ContextCompressor._token_est_cache
        key = hashlib.sha1(
            b"media:" + data[:65536].encode("utf-8", errors="replace")
        ).hexdigest()
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            return cached
        if data.startswith("data:") and ";base64," in data:
            raw_bytes = int((len(data) - data.index(";base64,") - 8) * 3 / 4)
        elif data.startswith(("http://", "https://")):
            raw_bytes = 0  # 远程 URL：无尺寸信息
        else:
            raw_bytes = int(len(data) * 3 / 4)  # 裸 base64
        if is_image or media_type.startswith("image/"):
            if raw_bytes <= 0:
                estimate = 1100  # 远程图片按压缩后典型值
            else:
                estimate = int(
                    ContextCompressor._IMAGE_BLOCK_BASE_TOKENS
                    + raw_bytes / 1024 * ContextCompressor._IMAGE_BLOCK_TOKENS_PER_KB
                )
                estimate = min(estimate, ContextCompressor._IMAGE_BLOCK_MAX_TOKENS)
        else:
            estimate = max(
                ContextCompressor._MEDIA_BLOCK_MIN_TOKENS,
                min(raw_bytes // 1024, ContextCompressor._MEDIA_BLOCK_MAX_TOKENS),
            )
        cache[key] = estimate
        cache.move_to_end(key)
        while len(cache) > ContextCompressor._TOKEN_EST_CACHE_MAX:
            cache.popitem(last=False)
        return estimate

    def should_compress(
            self,
            messages: List[Dict],
            *,
            last_input_tokens: int = 0,
            scope: str = "",
    ) -> bool:
        """判断是否需要压缩（真实用量优先，估算兜底；支持手动请求）。"""
        if not self.config.enabled or self._cooling_down(scope):
            return False
        if scope and scope in self._manual_requests:
            return True
        threshold = self.threshold_tokens()
        if threshold <= 0:
            return False
        tokens = max(last_input_tokens, self.estimate_tokens(messages))
        return tokens >= threshold

    def can_prepare(self, scope: str) -> bool:
        """手动指定焦点、停用或熔断时禁止采用预生成摘要。"""
        return self.config.enabled and self.config.prepare_ahead and not self._cooling_down(scope) and scope not in self._manual_requests

    def request_manual(self, scope: str, focus_topic: str = "") -> None:
        """请求手动压缩（下一轮 LLM 调用前生效），可指定保留焦点主题。"""
        self._manual_requests[scope] = focus_topic
        log(f"手动压缩请求已登记: scope={scope} focus={focus_topic or '无'}", tag="压缩")

    def pop_manual_focus(self, scope: str) -> Optional[str]:
        """消费该 scope 的手动压缩请求，返回焦点主题（无请求返回 None）。"""
        return self._manual_requests.pop(scope, None)

    def scope_lock(self, scope: str) -> asyncio.Lock:
        """持有者和等待者保留强引用，最后一个使用者退出后可回收。"""
        return self._scope_locks.setdefault(scope, asyncio.Lock())

    # ------------------------------------------------------------------
    # 压缩执行
    # ------------------------------------------------------------------

    async def compress_messages(
            self,
            base_messages: List[Dict],
            tool_chain: List[Dict],
            *,
            scope: str = "",
            focus_topic: str = "",
            preview: bool = False,
            defer_commit: bool = False,
            summarizer: Optional[Callable[[str], Any]] = None,
            tools: Optional[List[Dict]] = None,
    ) -> Tuple[List[Dict], List[Dict]]:
        """压缩上下文：保头保尾，中间轮次生成摘要。

        Args:
            base_messages: 基础上下文（system 层 + volatile + 对话历史）
            tool_chain: 当前会话的工具调用链
            scope: 对话 scope（用于缓存失效与手动请求消费）
            focus_topic: 手动压缩的焦点主题（该主题相关信息优先保留）
            summarizer: 摘要生成函数（默认用 mind.llm_chat）
            tools: 当前激活工具 schema 数组（传入时启用前缀复用摘要：
                摘要调用复用主对话 system+tools+消息前缀命中 KV 缓存）

        Returns:
            (新的 base_messages, 新的 tool_chain)
        """
        # 手动请求的焦点优先（compress_context 工具登记，本轮消费）
        manual_focus = self.pop_manual_focus(scope) if scope and not preview else None
        if manual_focus is not None:
            focus_topic = manual_focus
        before_tokens = self.estimate_tokens(base_messages + tool_chain)

        # 1. 分离头部 system 消息（stable/context/volatile 层整体保护）
        head_system: List[Dict] = []
        rest: List[Dict] = []
        for msg in base_messages:
            if msg.get("role") == "system" and not rest:
                head_system.append(msg)
            else:
                rest.append(msg)
        compressible = rest + tool_chain

        if len(compressible) < self.config.min_compressible:
            log("可压缩消息不足，跳过压缩", "DEBUG", tag="压缩")
            return base_messages, tool_chain

        # 2. 保头保尾
        first_n = self.config.protect_first_n
        last_n = self.config.protect_last_n
        if len(compressible) <= first_n + last_n:
            first_n = max(0, (len(compressible) - last_n) // 2)
        head = compressible[:first_n]
        tail = compressible[len(compressible) - last_n:] if last_n else []
        middle = compressible[first_n:len(compressible) - last_n if last_n else None]

        if not middle:
            log("中间轮次为空，无需压缩", "DEBUG", tag="压缩")
            return base_messages, tool_chain

        # 2.5 修复头部孤儿 tool_calls：head 末尾 assistant 的工具结果若落入
        # middle（将被压缩），则消息序列残缺导致 provider 400。
        # 优先把 middle 开头的对应 tool 结果并入 head；对不上则把该 assistant
        # 消息下放到 middle（其调用信息进摘要，不保留残缺调用结构）。
        head, middle = self._repair_head_orphans(head, middle)
        compressed_count = len(middle)

        # 2.55 捕获前缀复用摘要所需的请求前缀（须在 extraction 改写 middle 之前）：
        # head_system + head + middle 是 base_messages + tool_chain 的字节级前缀，
        # 亦即上一次真实请求（base + chain + exec_context）的前缀——摘要调用以此
        # 为前缀追加指令，即可复用供应商 KV 缓存（_extract_* 只做视图过滤，
        # 不改变前缀字节）。
        prefix_messages: Optional[List[Dict]] = None
        if self.config.prefix_reuse and tools:
            prefix_messages = head_system + head + middle

        # 2.6 分离前次压缩摘要：迭代更新而非"摘要的摘要"
        previous_summary, middle = self._extract_previous_summary(middle)

        # 2.7 用户原话保护：抽出 middle 中的 user 消息原文保留（参考 Mini-Agent），
        # 仅 assistant/tool/system 执行块进入摘要——用户的承诺/偏好/情感表达
        # 不经摘要模型的有损二次转述
        preserved_users, middle = self._extract_user_messages(middle)

        # 文件清单提取（确定性规则）：从本批被压缩的中间段的工作链提取
        # "读过/改过"的文件——不随摘要文本的有损转述衰减，跨多次压缩
        # 以独立 [已操作文件] 行在摘要区累积追加
        file_ops = _extract_file_operations(middle)
        # 与前次摘要消息中已有的清单合并（单调增长的事实链）
        if previous_summary:
            prev_ops = _extract_file_operations_from_summary(previous_summary)
            file_ops = {
                "read": _merge_list(prev_ops["read"], file_ops["read"]),
                "written": _merge_list(prev_ops["written"], file_ops["written"]),
            }

        # 3. 生成摘要（LLM 失败时回退确定性摘要；无新增内容则直接沿用前次摘要；
        # 中间段只剩用户原话时无需摘要，原文保留即无损）
        if not middle and previous_summary:
            summary = previous_summary
        elif not middle:
            summary = ""
        else:
            summary = await self._summarize(
                middle, summarizer,
                focus_topic=focus_topic, previous_summary=previous_summary,
                prefix_messages=prefix_messages, tools=tools, preview=preview,
            )

        # 4. 清理尾部孤儿 tool 消息（其 assistant 调用已被压缩），
        # 并折叠旧工具结果为单行摘要（规则预剪枝，不调 LLM）
        tail = self._sanitize_tail(tail)
        tail = self._fold_tail_tool_results(tail)

        # 5. 重组：头部 system + 保首轮 + 压缩反馈 + 保留的用户原话 + 保尾轮
        new_base = head_system + head
        user_note = ("下方长消息仅保留首尾，涉及省略部分时可按行号核对原文。"
                     if any((m.get("_source") or {}).get("excerpt") for m in preserved_users)
                     else "期间用户的原话完整保留在下方。")
        if summary:
            feedback_content = (
                f"{_COMPRESSION_FEEDBACK_PREFIX} 为节省上下文空间，之前 {compressed_count} 条对话已压缩为以下摘要。"
                "其中包含未完成任务与关键信息，请基于摘要继续：\n"
                f"{summary}"
            )
            if preserved_users:
                feedback_content += "\n" + user_note
            new_base.append({"role": "system", "content": feedback_content,
                             "_source": {"origin": "compression"}})
        elif preserved_users:
            new_base.append({"role": "system", "content": (
                f"{_COMPRESSION_FEEDBACK_PREFIX} 为节省上下文空间，早期 {compressed_count} 条执行过程已省略，"
                f"{user_note}"
            ), "_source": {"origin": "compression"}})
        new_base += preserved_users
        # 文件清单消息：独立承载，不随摘要文本衰减；下次压缩时经
        # _extract_file_operations_from_summary 从摘要文本回读合并
        file_list_msg = _render_file_list_message(file_ops)
        if file_list_msg:
            new_base.append({"role": "system", "content": file_list_msg,
                             "_source": {"origin": "compression"}})
        new_chain = tail

        # 配对断言：压缩产物中不允许存在结果残缺的工具组
        # （正常由 _repair_head_orphans 保证；残留残缺组由发送边界合成兜底结果）
        incomplete = self._find_incomplete_group(new_base + new_chain)
        if incomplete is not None:
            log(
                f"压缩后存在结果不完整的工具组（发送边界将合成兜底结果）: {incomplete}",
                "WARNING", tag="压缩",
            )

        if not preview and not defer_commit:
            self.commit_summary(scope, before_tokens, self.estimate_tokens(new_base + new_chain))
        return new_base, new_chain

    def commit_summary(self, scope: str, before_tokens: int, after_tokens: int) -> None:
        """仅在采用摘要时更新统计和前缀状态。"""
        self.metrics.record(before_tokens, after_tokens)
        log(f"上下文压缩完成: {before_tokens} -> {after_tokens} tokens", tag="压缩")

        # 6. 压缩后使 Prompt 层缓存失效（volatile 层内容已变化）
        try:
            from agent.context.prompt_layers import prompt_cache_manager
            prompt_cache_manager.invalidate(scope)
        except Exception:
            log("compress_messages 异常已忽略", "DEBUG")

    @staticmethod
    def _find_incomplete_group(messages: List[Dict]) -> Optional[str]:
        """返回首个结果不完整的 tool_call id（全部配对完整则 None）。"""
        pending: List[str] = []
        for m in messages:
            if m.get("tool_calls"):
                pending.extend(
                    tcid
                    for tc in m.get("tool_calls") or []
                    if isinstance(tc, dict) and (tcid := tc.get("id"))
                )
            elif m.get("role") == "tool":
                tcid = m.get("tool_call_id")
                if tcid in pending:
                    pending.remove(tcid)
        return pending[0] if pending else None

    @staticmethod
    def _repair_head_orphans(
            head: List[Dict],
            middle: List[Dict],
    ) -> Tuple[List[Dict], List[Dict]]:
        """修复头部末尾 assistant 的悬空 tool_calls。

        不变量：压缩后的消息序列中，每个携带 tool_calls 的 assistant 消息
        之后必须紧跟其全部 tool 结果消息，否则 provider 拒绝整个请求。
        按 tool_call id 配对处理整组：缺失结果在 middle 开头则全部并入 head，
        对不上则整组（assistant + 部分结果）下放到 middle 进摘要；
        组内顺序与全局消息顺序保持不变。
        """
        head = list(head)
        middle = list(middle)
        while True:
            # 找 head 尾部最后一个携带 tool_calls 的 assistant（组起点）
            idx = -1
            for i in range(len(head) - 1, -1, -1):
                if head[i].get("tool_calls"):
                    idx = i
                    break
            if idx < 0:
                break
            needed = [
                tc.get("id")
                for tc in head[idx].get("tool_calls") or []
                if isinstance(tc, dict) and tc.get("id")
            ]
            present = {
                m.get("tool_call_id")
                for m in head[idx + 1:]
                if m.get("role") == "tool"
            }
            missing = [tid for tid in needed if tid not in present]
            if not missing:
                break  # 最近的工具组完整；更早的组处于稳定历史中视为完整
            # 缺失结果在 middle 开头（边界切在组内）→ 按配对整组并入 head
            moved = False
            while (
                middle
                and middle[0].get("role") == "tool"
                and middle[0].get("tool_call_id") in missing
            ):
                head.append(middle.pop(0))
                moved = True
            if moved:
                continue  # 重新校验该组完整性
            # 缺失结果不在 middle 开头 → 整组下放到 middle 进摘要（保持顺序）
            group = head[idx:]
            del head[idx:]
            middle = group + middle
        return head, middle

    async def _summarize(
            self,
            middle: List[Dict],
            summarizer: Optional[Callable[[str], Any]],
            *,
            focus_topic: str = "",
            previous_summary: str = "",
            prefix_messages: Optional[List[Dict]] = None,
            preview: bool = False,
            tools: Optional[List[Dict]] = None,
    ) -> str:
        """生成中间轮次摘要（LLM 优先，失败回退确定性拼接）。

        previous_summary 非空时走迭代更新：LLM 将既有摘要与本次片段合并，
        避免多次压缩退化为"摘要的摘要"。

        prefix_messages + tools 非空时走前缀复用路径：摘要调用复用主对话
        system+tools+消息前缀（字节级命中 KV 缓存），指令作为末条 user 消息；
        该路径失败时先回退文本渲染路径，再回退确定性摘要。
        """
        focus_directive = (
            _FOCUS_DIRECTIVE.format(focus_topic=focus_topic) if focus_topic else ""
        )
        previous_block = (
            _PREVIOUS_SUMMARY_BLOCK.format(previous_summary=previous_summary)
            if previous_summary else ""
        )

        # 前缀复用路径（辅助调用复用主对话前缀，命中供应商 KV 缓存）
        if prefix_messages and tools:
            try:
                if preview:
                    self.metrics.prepared_input_estimate += self.estimate_request_tokens(prefix_messages, tools)
                text = await self._summarize_with_prefix(
                    prefix_messages, tools, focus_directive, previous_block,
                )
                if text:
                    return text
            except Exception as exc:
                self.metrics.failures += int(not preview)
                log(
                    f"前缀复用摘要失败，回退文本渲染路径: {exc}",
                    "WARNING", tag="压缩",
                )

        if summarizer is None:
            summarizer = getattr(self._model, "summarize_text", None)
        if summarizer is None:
            # LLM 摘要不可用：直接走确定性拼接（docstring 声明的回退语义）
            fallback = self._fallback_summary(middle)
            if previous_summary:
                return f"{previous_summary}\n{fallback}"
            return fallback

        async def _call(batch: List[Dict]) -> str:
            prompt = _SUMMARY_PROMPT.format(
                max_chars=self.config.summary_max_chars,
                conversation=self._render_for_summary(batch),
                focus_directive=focus_directive,
                previous_block=previous_block,
            )
            if preview:
                self.metrics.prepared_input_estimate += self.estimate_tokens([{"role": "user", "content": prompt}])
            result = summarizer(prompt)
            if hasattr(result, "__await__"):
                result = await result
            return (getattr(result, "content", None) or str(result or "")).strip()

        try:
            try:
                text = await _call(middle)
            except Exception as exc:
                # 摘要请求自身超窗口：从最老端丢弃三分之一重试一次
                # （保尾部近期内容；再次溢出则落入确定性回退）
                from agent.llm.resilience.classifier import (
                    ErrorCategory,
                    classify_llm_error,
                )
                overflow = (
                    classify_llm_error(exc).category
                    is ErrorCategory.CONTEXT_OVERFLOW
                )
                if not overflow or len(middle) <= 4:
                    raise
                dropped = max(1, len(middle) // 3)
                log(f"摘要请求上下文超限，丢弃最老 {dropped} 条重试", "WARNING", tag="压缩")
                text = await _call(middle[dropped:])
            if text:
                return text[: self.config.summary_max_chars]
        except Exception as exc:
            self.metrics.failures += int(not preview)
            log(f"压缩摘要生成失败，回退确定性摘要: {exc}", "WARNING", tag="压缩")
        fallback = self._fallback_summary(middle)
        if previous_summary:
            return f"{previous_summary}\n{fallback}"
        return fallback

    async def _summarize_with_prefix(
            self,
            prefix_messages: List[Dict],
            tools: List[Dict],
            focus_directive: str,
            previous_block: str,
    ) -> str:
        """前缀复用摘要：主对话前缀 + 摘要指令（末条 user 消息）经统一入口调用。

        与 dsh summarizer 的关键对齐：保留会话自身的 system/tools/消息前缀，
        摘要调用即上一次真实请求的字节级前缀扩展，供应商 KV 缓存被复用而非
        失效；唯一的新增输入是末尾的压缩指令。经 ModelInvoker.invoke 走
        decorate_messages（断点按 _layer 锚点放置）+ normalize_for_send
        （剥离 _layer）+ purpose="compress" 分桶统计。

        Returns:
            摘要文本（截断至 summary_max_chars）；空串表示调用成功但无输出，
            由调用方决定回退。

        Raises:
            Exception: LLM 调用失败（mind 未就绪/网络/模型异常），
            由 _summarize 捕获并回退文本渲染路径。
        """
        model = self._model
        invoke = getattr(model, "invoke", None)
        if invoke is None:
            raise RuntimeError("模型调用器不支持 invoke")
        directive = {
            "role": "user",
            "content": _SUMMARY_DIRECTIVE.format(
                max_chars=self.config.summary_max_chars,
                focus_directive=focus_directive,
                previous_block=previous_block,
            ),
        }
        # tool_choice="none"：tools 数组随前缀保留（缺它前缀从第 0 字节就不匹配），
        # 但禁止摘要模型发起工具调用；指令文案亦明确要求只输出摘要。
        # cache_tail_anchor=False：前缀+指令是一次性请求（下一发主对话已是压缩后
        # 的新上下文），链尾增量断点写入的缓存条目永不会被读——层锚点保留照常吃
        # 缓存读，只省掉这笔纯写入费。
        result = await invoke(
            prefix_messages + [directive],
            tools,
            None,
            tool_choice="none",
            purpose="compress",
            cache_tail_anchor=False,
        )
        text = (getattr(result, "content", "") or "").strip()
        if text:
            log(
                f"前缀复用摘要完成: 前缀 {len(prefix_messages)} 条消息, "
                f"输出 {len(text)} 字符",
                "DEBUG", tag="压缩",
            )
        return text[: self.config.summary_max_chars]

    @staticmethod
    def _extract_previous_summary(middle: List[Dict]) -> Tuple[str, List[Dict]]:
        """从中间段分离前次压缩反馈消息，返回 (前次摘要正文, 剩余消息)。"""
        previous_parts: List[str] = []
        fresh: List[Dict] = []
        for msg in middle:
            content = msg.get("content")
            if (
                msg.get("role") == "system"
                and isinstance(content, str)
                and content.startswith(_COMPRESSION_FEEDBACK_PREFIX)
            ):
                # 反馈格式：首行为说明头，第二行起为摘要正文；
                # 无换行时去除前缀头，避免把说明头当作摘要喂回 LLM
                if "\n" in content:
                    previous_parts.append(content.split("\n", 1)[1])
                else:
                    previous_parts.append(content[len(_COMPRESSION_FEEDBACK_PREFIX):].strip())
            else:
                fresh.append(msg)
        return "\n".join(previous_parts), fresh

    def _extract_user_messages(
            self,
            middle: List[Dict],
    ) -> Tuple[List[Dict], List[Dict]]:
        """抽出 middle 中的真用户原话保留，返回 (保留的 user 消息, 剩余待摘要消息)。

        用户原话（承诺/偏好/情感表达）对陪伴场景价值高，而摘要是有损二次
        转述——语气与细节会丢。保留原文让模型始终读到用户确切说过的话
        （参考 Mini-Agent 压缩策略：user 消息全文保留，仅压缩执行块）。

        只保留携带到达元数据标签的真用户消息（is_genuine_user_message）；
        机器生成的 user 角色消息（proactive 指令/prefill 修复的独白等）
        属于执行块，留在 middle 随摘要正常压缩。
        单条超 user_max_chars 时截断兜底，防超大粘贴常驻上下文；
        非纯文本内容（视觉图片 block 列表等）不抽出，随摘要处理。
        """
        preserved: List[Dict] = []
        rest: List[Dict] = []
        for msg in middle:
            source = msg.get("_source") or {}
            if msg.get("role") == "user" and (source.get("pending") or source.get("excerpt")):
                preserved.append(msg)
            elif self.config.keep_user_messages and is_genuine_user_message(msg):
                content = msg["content"]
                limit = self.config.user_max_chars
                if limit > 0 and len(content) > limit:
                    ref = f"，可用 get_conversation(row_id={source['id']}) 回读" if source.get("id") else ""
                    half = limit // 2
                    marker = f"…（中间已截断，原文 {len(content)} 字符{ref}）…"
                    msg = {**msg, "content": content[:half] + marker + content[-(limit - half):],
                           "_source": {**source, "excerpt": True}}
                preserved.append(msg)
            else:
                rest.append(msg)
        return preserved, rest

    @staticmethod
    def _render_for_summary(messages: List[Dict]) -> str:
        """将消息渲染为摘要输入文本（工具结果规则折叠 + 重复去重 + 超长截断）。

        规则预剪枝（不调 LLM）：
        工具结果正文对摘要价值低，折叠为单行；相同结果只保留首份。
        渲染结果经统一出向边界清洗：对话内容可能包含用户粘贴的密钥、
        孤代理字符，直接喂给摘要模型有泄漏与 400 双重风险。
        """
        # 工具名映射：tool_call_id → 工具名（折叠结果时标注来源）
        name_map: Dict[str, str] = {}
        for msg in messages:
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                name_map[tc.get("id", "")] = fn.get("name", "?")

        lines: List[str] = []
        seen_tool_outputs: set = set()
        for msg in messages:
            role = msg.get("role", "?")
            content = msg.get("content")
            if role == "tool":
                lines.append(ContextCompressor._fold_tool_result_line(
                    name_map.get(msg.get("tool_call_id", ""), "tool"),
                    content, seen_tool_outputs,
                ))
                continue
            if isinstance(content, str) and content:
                lines.append(f"[{role}] {content[:500]}")
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                lines.append(f"[tool_call] {fn.get('name', '?')}({str(fn.get('arguments', ''))[:200]})")
        from core.sanitizer import sanitize_for_context
        return sanitize_for_context("\n".join(lines), max_chars=24_000)

    @staticmethod
    def _fold_tool_result_line(name: str, content: Any, seen: set) -> str:
        """工具结果折叠为单行摘要：错误保留原因，成功截断正文，重复结果省略。"""
        text = content if isinstance(content, str) else str(content or "")
        if text in seen:
            return f"[工具结果] {name}: （与上文重复，已省略）"
        seen.add(text)
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if err or parsed.get("success") is False or parsed.get("ok") is False:
                # 复用统一错误提取（含 notes/returncode 回退），与思维环路口径一致
                return f"[工具结果] {name}: 执行失败: {extract_error_text(parsed)[:150]}"
        head = text[:120].replace("\n", " ")
        suffix = f"…（原文 {len(text)} 字符）" if len(text) > 120 else ""
        return f"[工具结果] {name}: {head}{suffix}"

    def _fold_tail_tool_results(self, tail: List[Dict]) -> List[Dict]:
        """折叠尾部旧工具结果为单行摘要（最新 tool_result_fold_keep 条保留完整原文）。

        尾部消息每轮常驻上下文，旧工具结果的正文细节对后续推理价值低，
        折叠可显著降低常驻 token；最新几条保留原文供 AI 处理当前任务。
        """
        tool_positions = [i for i, m in enumerate(tail) if m.get("role") == "tool"]
        if len(tool_positions) <= self.config.tool_result_fold_keep:
            return tail
        fold_set = set(tool_positions[: len(tool_positions) - self.config.tool_result_fold_keep])
        name_map: Dict[str, str] = {}
        for msg in tail:
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                name_map[tc.get("id", "")] = fn.get("name", "?")
        seen: set = set()
        folded: List[Dict] = []
        for i, msg in enumerate(tail):
            if i in fold_set:
                line = self._fold_tool_result_line(
                    name_map.get(msg.get("tool_call_id", ""), "tool"),
                    msg.get("content"), seen,
                )
                folded.append({**msg, "content": line})
            else:
                folded.append(msg)
        return folded

    @staticmethod
    def _fallback_summary(messages: List[Dict]) -> str:
        """确定性摘要：提取用户消息与工具名（无 LLM 时的兜底）。"""
        user_lines = [
            (msg.get("content") or "")[:200]
            for msg in messages
            if msg.get("role") == "user" and isinstance(msg.get("content"), str)
        ]
        tool_names = [
            (tc.get("function", {}) or {}).get("name", "")
            for msg in messages
            for tc in (msg.get("tool_calls") or [])
            if isinstance(tc, dict)
        ]
        parts: List[str] = []
        if user_lines:
            parts.append("用户消息要点:\n" + "\n".join(f"- {line}" for line in user_lines[:10]))
        if tool_names:
            parts.append(f"已调用工具: {', '.join(dict.fromkeys(tool_names))}")
        return "\n".join(parts) or "（早期对话已省略）"

    @staticmethod
    def _sanitize_tail(tail: List[Dict]) -> List[Dict]:
        """清理尾部孤儿 tool 消息（其 assistant 调用已被压缩掉）。"""
        cleaned = list(tail)
        while cleaned and cleaned[0].get("role") == "tool":
            cleaned.pop(0)
        return cleaned


# ------------------------------------------------------------------
# 配置注册
# ------------------------------------------------------------------

_COMPRESSION_CONFIGS = {
    "context/compression": {
        "compression_enabled": {
            "description": "是否启用上下文自动压缩",
            "default": True,
        },
        "compression_prepare_ahead": {
            "description": "接近压缩阈值时在工具等待期间预备一次历史摘要，可能增加一次摘要调用",
            "default": True,
            "advanced": True,
        },
        "compression_prefix_reuse": {
            "description": "压缩摘要调用复用主对话前缀（system+tools+消息）以命中 KV 缓存；"
                           "关闭则回退独立的文本渲染摘要请求",
            "default": True,
            "advanced": True,
        },
        "compression_threshold_percent": {
            "description": "压缩触发阈值（占模型上下文窗口比例）",
            "default": 0.75,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "compression_protect_first_n": {
            "description": "压缩时保留的首部消息数",
            "default": 2,
            "advanced": True,
            "unit": "条",
        },
        "compression_protect_last_n": {
            "description": "压缩时保留的尾部消息数",
            "default": 10,
            "advanced": True,
            "unit": "条",
        },
        "compression_summary_max_chars": {
            "description": "压缩摘要最大字符数",
            "default": 2000,
            "advanced": True,
            "unit": "字符",
        },
        "compression_tool_fold_keep": {
            "description": "压缩时尾部保留完整原文的最新工具结果条数（更早的折叠为单行摘要）",
            "default": 4,
            "advanced": True,
            "unit": "条",
        },
        "compression_keep_user_messages": {
            "description": "压缩时保留中间段 user 消息原文（用户承诺/偏好不经摘要有损转述）",
            "default": True,
        },
        "compression_user_max_chars": {
            "description": "压缩时保留的 user 消息单条字符上限（0 = 不截断）",
            "default": 2000,
            "advanced": True,
            "unit": "字符",
        },
        "compression_microcompact_threshold": {
            "description": "容量达到压缩阈值后，允许 Microcompact 的最少工具链条数（0 = 关闭）",
            "default": 40,
            "advanced": True,
            "unit": "条",
        },
        "compression_microcompact_keep": {
            "description": "Microcompact 保留的最新工具结果条数",
            "default": 6,
            "advanced": True,
            "unit": "条",
        },
    },
}

from core.config import register_configs_safe  # noqa: E402

register_configs_safe(_COMPRESSION_CONFIGS)
