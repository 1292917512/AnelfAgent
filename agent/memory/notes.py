"""便签记忆 -- Markdown 文件形式的持久化笔记。

支持 memory.md（常青知识）和 memory/ 目录下的多文件管理。
Agent 每次对话时自动读取注入到上下文，并可通过工具随时编辑更新。

Model Experience（read_memory_file 常驻 always）:
- 模型看到什么：所有会话的 tools 数组常驻 read_memory_file（recall 的 file 来源
  标注可直接作为其 file_path，描述中已说明行号后缀剥离规则；支持 offset/limit
  窗口分段与 tail_lines 取尾部，超大文件全量读取被拒时模型有明确的分段出路）
- token 影响：读取 schema 约 140 token，写入说明另含一条专题索引提示（随 tools 前缀缓存命中）
- 显式读取含领域链接的窗口，可附最多两个已核验的原件预览；只占当次工具结果。
- 缓存影响：升级部署后 tools 数组变化一次属预期，此后字节稳定不破前缀
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from uuid import uuid4

from core.entity import EntityRegistry
from core.file_utils import file_write_lock
from core.log import log
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import activate_group, deferred_tool

from .memory_utils import list_memory_md_files
from .note_directory import note_directory
from .note_references import has_domain_links
from .recall_policy import reference_note_dirs
from .topic_conclusions import mask_conclusions, parse_pins, read_topic_evidence, replace_conclusion, topic_path

EntityRegistry.register_group_order("notes", 12)

_memory_dir: Optional[Path] = None


def get_notes_path() -> Path:
    """获取主便签文件路径（memory/memory.md）。"""
    return get_memory_dir() / "memory.md"


def get_skills_note_path() -> Path:
    """附入主便签静态指南的常用工作流文件。"""
    return get_memory_dir() / "skills.md"


def get_memory_dir() -> Path:
    """获取记忆文件目录（数据目录，默认 config/memory/）。"""
    if _memory_dir:
        return _memory_dir
    from core.path import ConfigPaths
    return Path(ConfigPaths.MEMORY_DIR)


def _default_notes_root() -> str:
    """便签树根目录的绝对路径（即数据目录，相对路径基于项目根解析）。"""
    from core.path import ConfigPaths, project_root

    path = Path(ConfigPaths.MEMORY_DIR)
    if not path.is_absolute():
        path = Path(project_root()) / path
    return str(path.resolve())


def _register_volume() -> None:
    from core.storage_volume import VolumeDescriptor, VolumeKind, register_volume

    register_volume(VolumeDescriptor(
        volume_id="notes",
        name="便签记忆",
        description="Markdown 便签树（根级便签、事件、群、画像备份与 projects/topics 专题便签；路径即数据根）",
        kind=VolumeKind.NOTES_TREE,
        default_path=_default_notes_root,
    ))


_register_volume()


def load_notes_content() -> str:
    """读取主便签文件内容，文件不存在返回空字符串。"""
    p = get_notes_path()
    try:
        return p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def save_notes_content(content: str) -> None:
    """覆盖写入主便签文件内容（原子写入，``_atomic_write`` 的公开入口）。

    系统受管区块（AUTO 标记对）必须逐字节保留——本入口服务 AI 工具与
    Web 编辑，系统自身的区块维护走 update_memory_status_block。
    """
    write_memory_file("memory/memory.md", content)


# ------------------------------------------------------------------
# 目录组织与迁移
# ------------------------------------------------------------------

# 顶层散落文件 → 分类子目录的迁移规则（文件名正则 -> 子目录）
_LAYOUT_MIGRATIONS = (
    (re.compile(r"^\d{4}-\d{2}-\d{2}\.md$"), "events"),
    (re.compile(r"^group_.*\.md$"), "groups"),
)


def migrate_memory_layout() -> List[str]:
    """将顶层散落的记忆文件迁移到分类子目录（幂等，可重复执行）。

    日期文件（YYYY-MM-DD.md）→ events/；群文件（group_*.md）→ groups/。
    同名目标已存在时仅清理字节完全相同的副本，内容分歧时保留两个原件。
    """
    memory_dir = get_memory_dir()
    if not memory_dir.is_dir():
        return []
    moved: List[str] = []
    for f in sorted(memory_dir.iterdir()):
        if not f.is_file() or f.suffix != ".md":
            continue
        for pattern, subdir in _LAYOUT_MIGRATIONS:
            if not pattern.match(f.name):
                continue
            target_dir = memory_dir / subdir
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / f.name
            with file_write_lock(f), file_write_lock(target):
                if f.is_symlink() or target.is_symlink() or not f.is_file():
                    break
                if target.exists():
                    if target.is_file() and f.read_bytes() == target.read_bytes():
                        f.unlink()
                        moved.append(f"{f.name} 目标已存在，删除相同副本")
                else:
                    f.rename(target)
                    moved.append(f"{f.name} -> {subdir}/")
            break
    if moved:
        log(f"记忆目录迁移: {len(moved)} 个文件已整理", tag="记忆")
    return moved


# ------------------------------------------------------------------
# events 日期便签生命周期（超期自动归档）
# ------------------------------------------------------------------

_EVENT_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")


@dataclass(frozen=True)
class ExpiredEventNote:
    """超过保留期的 events 日期便签。"""

    path: str        # 工作区相对路径，如 memory/events/2026-05-07.md
    abs_path: Path
    date: str        # YYYY-MM-DD


def get_events_dir() -> Path:
    """获取 events 日期便签目录（memory/events/）。"""
    return get_memory_dir() / "events"


def list_expired_events(
    retention_days: int, today: Optional[date] = None
) -> List[ExpiredEventNote]:
    """列出超过保留天数的 events 日期便签，按日期升序。

    便签日期早于 today - retention_days 视为过期（恰好满 retention_days 天仍保留）。
    非日期命名的文件忽略。
    """
    events_dir = get_events_dir()
    if not events_dir.is_dir():
        return []
    ref = today or datetime.now().date()
    cutoff = ref - timedelta(days=retention_days)
    expired: List[ExpiredEventNote] = []
    for f in sorted(events_dir.iterdir()):
        if not f.is_file():
            continue
        m = _EVENT_DATE_RE.match(f.name)
        if not m:
            continue
        try:
            d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        if d < cutoff:
            expired.append(ExpiredEventNote(
                path=f"memory/events/{f.name}", abs_path=f, date=m.group(1),
            ))
    return expired


_EVENT_CLAIM = re.compile(r"^\.archive-(\d{4}-\d{2}-\d{2})-([0-9a-f]{64})-([0-9a-f]{32})\.pending$")


def _finish_event_claim(target: Path, claim: Path, revision: str) -> bool:
    """仅销毁实际领到且已完成提炼的修订，编辑器另存的同名文件独立保留。"""
    if _note_revision(target, claim.read_bytes()) == revision:
        claim.unlink()
        return True
    try:
        # 硬链接原子恢复且不覆盖同名新便签。卷不支持时另存可见的 Markdown。
        os.link(claim, target)
    except OSError as exc:
        recovered = target.parent / "recovered" / f"{target.stem}-{uuid4().hex}.md"
        if recovered.parent.is_symlink() or not recovered.resolve().is_relative_to(target.parent):
            raise OSError("恢复目录已重定向，保留待归档文件") from exc
        recovered.parent.mkdir(exist_ok=True)
        claim.rename(recovered)
        log(f"日期便签在归档时变化，原件保留于 {recovered.relative_to(get_memory_dir().resolve())}", "WARNING", tag="记忆")
    else:
        claim.unlink()
    return False


def finish_interrupted_event_archives() -> bool:
    """恢复进程在认领和最终校验之间退出留下的文件。"""
    events = get_events_dir().resolve()
    if not events.is_relative_to(get_memory_dir().resolve()):
        return False
    changed = False
    for claim in events.glob(".archive-*.pending"):
        match = _EVENT_CLAIM.fullmatch(claim.name)
        if not match or claim.is_symlink() or not claim.is_file():
            continue
        target = events / f"{match[1]}.md"
        try:
            with file_write_lock(target):
                _finish_event_claim(target, claim, match[2])
            changed = True
        except OSError as exc:
            log(f"待归档文件保留供重试 {claim.name}: {exc}", "WARNING", tag="记忆")
    return changed


def archive_event_file(note: ExpiredEventNote, revision: str) -> bool:
    """将实际删除的文件同卷认领后再校验，避免外部原子换档落入校验与删除的间隙。"""
    target = resolve_memory_file(note.path)
    _check_note_delete_target(target)
    if target != get_events_dir().resolve() / f"{note.date}.md" or not _EVENT_DATE_RE.fullmatch(target.name):
        raise ValueError("归档只处理日期便签原件")
    with file_write_lock(target):
        if not target.exists():
            return False
        _check_note_revision(target, _note_snapshot(target)[1], revision)
        claim = target.with_name(f".archive-{note.date}-{revision}-{uuid4().hex}.pending")
        target.rename(claim)
        return _finish_event_claim(target, claim, revision)


# ------------------------------------------------------------------
# 主便签智能加载（注入预算控制）
# ------------------------------------------------------------------

# 高优先级章节关键词：行为准则类内容必须完整保留
_HIGH_PRIORITY_KEYWORDS = (
    "主人教导", "权限", "待确认", "待跟进",
)

# 一级标题分界点：之前为静态指南（归 stable 层），之后为动态状态（归 context 层）
_DYNAMIC_SPLIT_MARKER = "# 当前状态"

# 「当前状态」标题行容错匹配：允许任意标题层级与前缀编号（## 四、当前状态 等），
# 主便签经人工/AI 演进后标题形式可能漂移，分界语义锚定标题文本而非精确字节
_STATUS_HEADING_RE = re.compile(
    r"^#{1,6}\s*(?:[一二三四五六七八九十百\d]+[、.．]\s*)?当前状态[^\n]*$",
    re.MULTILINE,
)

# 主便签中的系统受管状态区块标记：区块内容仅由对应系统维护路径重写，AI/用户手写部分不动
AUTO_STATUS_BEGIN = "<!-- AUTO:memory-status BEGIN -->"
AUTO_STATUS_END = "<!-- AUTO:memory-status END -->"
AUTO_HEARTBEAT_BEGIN = "<!-- AUTO:heartbeat-status BEGIN -->"
AUTO_HEARTBEAT_END = "<!-- AUTO:heartbeat-status END -->"

# 系统受管区块（<!-- AUTO:name BEGIN/END --> 标记对）：内容由系统写入路径维护，
# 便签写工具必须逐字节保留（写保护见 _assert_managed_blocks_intact）
_MANAGED_BLOCK_RE = re.compile(
    r"<!-- AUTO:([\w-]+) BEGIN -->.*?<!-- AUTO:\1 END -->",
    re.DOTALL,
)


def _managed_markers(name: str) -> tuple[str, str]:
    """受管区块名 → (起始标记, 结束标记)。"""
    return f"<!-- AUTO:{name} BEGIN -->", f"<!-- AUTO:{name} END -->"


def _split_at_status_heading(content: str) -> tuple[str, str]:
    """以「当前状态」标题行为分界拆分主便签，返回（静态指南段, 动态状态段）。

    动态段含标题行本身；无匹配时返回（全文, ""）——此时全文按静态指南处理。
    """
    m = _STATUS_HEADING_RE.search(content)
    if not m:
        return content, ""
    return content[:m.start()], content[m.start():]


def _assert_managed_blocks_intact(old_text: str, new_text: str) -> None:
    """校验系统受管区块（AUTO 标记对）在写入后逐字节保留，被改动/删除时拒绝。

    系统写入路径（update_managed_block 等）直接走 _atomic_write，
    不经过本校验；便签写工具（AI/Web）一律先校验再落盘。
    """
    for match in _MANAGED_BLOCK_RE.finditer(old_text):
        if match.group(0) not in new_text:
            raise ValueError(
                f"系统受管区块（AUTO:{match.group(1)}）不允许修改或删除，"
                "该区块由系统自动维护，请只编辑标记外的内容"
            )


def update_managed_block(name: str, body: str) -> bool:
    """更新主便签中指定名称的系统受管区块，返回是否发生写入。

    区块固定位于 `# 当前状态` 动态分界之后（context 层读取时被剥离，
    由对应 builder 单独注入尾部动态区），避免污染 stable 层提示缓存；
    内容未变化时不写文件（避免无意义重索引与缓存失效）。
    """
    begin, end = _managed_markers(name)
    path = get_notes_path()
    with file_write_lock(path):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        block = f"{begin}\n{body.rstrip()}\n{end}"
        if begin in text and end in text:
            pre, rest = text.split(begin, 1)
            _, post = rest.split(end, 1)
            new_text = pre + block + post
        else:
            static_part, dynamic_part = _split_at_status_heading(text)
            if dynamic_part:
                heading_line, _, rest = dynamic_part.partition("\n")
                new_text = static_part + heading_line + "\n\n" + block + "\n" + rest
            else:
                new_text = text.rstrip() + f"\n\n{_DYNAMIC_SPLIT_MARKER}\n\n{block}\n"
        if new_text == text:
            return False
        _atomic_write(path, new_text)
        return True


def read_managed_block(name: str) -> str:
    """读取指定受管区块的正文（不存在或为空返回空串）。"""
    begin, end = _managed_markers(name)
    content = load_notes_content()
    if begin not in content or end not in content:
        return ""
    _, rest = content.split(begin, 1)
    body, _ = rest.split(end, 1)
    return body.strip()


def update_memory_status_block(body: str) -> bool:
    """更新记忆状态受管区块（AUTO:memory-status）。"""
    return update_managed_block("memory-status", body)


async def update_memory_status_block_async(body: str) -> bool:
    """供异步维护调用，主便签读改写由路径锁协调。"""
    return update_memory_status_block(body)


async def update_heartbeat_status_block_async(body: str) -> bool:
    """更新心跳态势受管区块（AUTO:heartbeat-status）的加锁异步变体。"""
    return update_managed_block("heartbeat-status", body)

_SECTION_SPLIT_RE = re.compile(r"(?=^## )", re.MULTILINE)


def _smart_truncate_notes(content: str, max_chars: int) -> str:
    """按章节优先级裁剪主便签，控制注入上下文的字符预算。

    高优先级章节（主人教导/权限/待办等行为准则）完整保留；
    其余章节按序填充剩余预算，放不下的折叠为标题 + 查阅提示。
    """
    if len(content) <= max_chars:
        return content

    parts = _SECTION_SPLIT_RE.split(content)
    preamble = parts[0] if not parts[0].startswith("## ") else ""
    sections = [p for p in parts if p.startswith("## ")]

    kept: List[str] = []
    folded: List[str] = []
    used = len(preamble)

    for section in sections:
        heading = section.split("\n", 1)[0].strip()
        is_high = any(kw in heading for kw in _HIGH_PRIORITY_KEYWORDS)
        if is_high:
            kept.append(section)
            used += len(section)
        elif used + len(section) <= max_chars:
            kept.append(section)
            used += len(section)
        else:
            folded.append(heading)

    result = preamble + "".join(kept)
    if folded:
        result += (
            "\n## 已折叠章节（内容未加载）\n"
            + "\n".join(f"- {h}" for h in folded)
            + "\n（以上章节已折叠以节省上下文，需要时用 read_section 工具读取，"
              "文件路径 memory/memory.md）\n"
        )
    log(
        f"主便签智能加载: {len(content)} -> {len(result)} 字符 "
        f"(保留 {len(kept)} 节, 折叠 {len(folded)} 节)",
        "DEBUG", tag="记忆",
    )
    return result


def _atomic_write(target: Path, content: str) -> None:
    """原子写入文件并调度该文件的 chunks 增量重新索引。"""
    from core.file_utils import atomic_write_text

    if "（待核原件 " in content and target.is_file():
        key = "memory/" + target.resolve().relative_to(get_memory_dir().resolve()).as_posix()
        if topic_path(key):
            _, claims = mask_conclusions(key, target.read_text(encoding="utf-8"))
            lines = set(content.splitlines())
            if any(claim.pointer in lines for claim in claims):
                raise ValueError("待核行是查阅提示；请保留原稿，用 write_section 的 evidence 更新该行")
    atomic_write_text(target, content)
    _schedule_file_resync(target)


@contextlib.contextmanager
def _note_write_guard(target: Path) -> Iterator[None]:
    """读改写共用原子写的路径锁；心跳日志按其写入方的顺序先取日志锁。"""
    if target.name == "heartbeat.md":
        from agent.heartbeat.log import heartbeat_log_lock
        with heartbeat_log_lock(), file_write_lock(target):
            yield
    else:
        with file_write_lock(target):
            yield


def _schedule_file_resync(file_path: Path) -> None:
    """MD 文件写入后异步触发该文件的 chunks 增量重新索引。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_resync_single_file(file_path))


async def _resync_single_file(file_path: Path) -> None:
    """对单个 MD 文件重新生成 chunks 索引（仅该文件，不做全工作区扫描）。"""
    try:
        from agent.runtime.singleton import require_runtime
        rt = require_runtime()
        store = rt.memory_store
        embedder = rt.embedder
        if not store:
            return
        from agent.memory.memory_sync import index_single_file
        rel_path = f"memory/{file_path.resolve().relative_to(get_memory_dir().resolve()).as_posix()}"
        await index_single_file(store, embedder, file_path, rel_path, remove_missing=True)
    except Exception as e:
        from core.log import log as _log
        _log(f"文件索引增量同步失败: {e}", "DEBUG", tag="思维")


def _with_line_numbers(content: str, start: int = 1) -> str:
    """为文本内容每行添加行号前缀，格式为 `{N} | {line}`。"""
    lines = content.splitlines()
    end = start + len(lines) - 1
    width = max(len(str(end)), 1)
    return "\n".join(f"{start + i:{width}d} | {line}" for i, line in enumerate(lines))


# 读取预算：全量读取字符上限（超出引导分段读取）；分段窗口行数/字符双上限
# （便签存在单行数千字符的台账条目，仅行数上限兜不住窗口体积）
_FULL_READ_MAX_CHARS = 200_000
_WINDOW_MAX_LINES = 500
_WINDOW_MAX_CHARS = 100_000


def _apply_window_budget(window: List[str], keep_tail: bool) -> tuple[List[str], int]:
    """窗口预算收敛（行数/字符双上限），返回（收敛后的行, 裁掉的行数）。

    offset 窗口保留起点侧，tail 窗口保留最新侧。
    """
    dropped = 0
    excess = len(window) - _WINDOW_MAX_LINES
    if excess > 0:
        if keep_tail:
            del window[:excess]
        else:
            del window[len(window) - excess:]
        dropped = excess
    chars = sum(len(line) + 1 for line in window)
    while window and chars > _WINDOW_MAX_CHARS:
        line = window.pop(0) if keep_tail else window.pop()
        chars -= len(line) + 1
        dropped += 1
    return window, dropped


def list_all_memory_files() -> list[Dict[str, str]]:
    """列出所有 MD 便签文件及其大小。"""
    memory_dir = get_memory_dir()
    paths = list_memory_md_files(memory_dir)
    files: list[Dict[str, str]] = []
    for p in paths:
        rel = f"memory/{p.relative_to(memory_dir).as_posix()}"
        try:
            content, revision = _note_snapshot(p)
            files.append({
                "path": rel,
                "size": str(p.stat().st_size),
                "lines": str(content.count("\n") + 1),
                "revision": revision,
            })
        except Exception:
            files.append({"path": rel, "size": "0", "lines": "0"})
    return files


def resolve_memory_file(file_path: str) -> Path:
    """将 memory/ 索引键解析为记忆数据目录内的 Markdown 文件绝对路径。"""
    key = Path(file_path.replace("\\", "/"))
    if key.is_absolute() or not key.parts or key.parts[0] != "memory" or ".." in key.parts:
        raise ValueError("请使用 memory/ 开头的便签索引路径，如 memory/memory.md；普通文件请用文件工具")
    root = get_memory_dir().resolve()
    target = root.joinpath(*key.parts[1:]).resolve()
    if not target.is_relative_to(root):
        raise ValueError("路径超出记忆数据目录")
    if target.suffix != ".md":
        raise ValueError("只允许操作 .md 文件")
    return target


class NoteConflict(ValueError):
    """文件内容或存在状态已经变化。"""


def _note_revision(target: Path, data: bytes | None) -> str:
    key = target.resolve().relative_to(get_memory_dir().resolve()).as_posix()
    digest = hashlib.sha256(key.encode("utf-8"))
    if data is not None:
        digest.update(b"\0")
        digest.update(data)
    return digest.hexdigest()


def _note_snapshot(target: Path) -> tuple[str, str]:
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return "", _note_revision(target, None)
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n"), _note_revision(target, raw)


def read_note_snapshot(file_path: str) -> tuple[str, str]:
    """从同一次文件读取取得编辑正文和路径绑定的修订，空文件与缺失文件可区分。"""
    return _note_snapshot(resolve_memory_file(file_path))


def _note_key(file_path: str) -> str:
    return "memory/" + resolve_memory_file(file_path).relative_to(get_memory_dir().resolve()).as_posix()


def _check_note_revision(target: Path, current: str, expected: str | None) -> None:
    if expected is not None and current != expected:
        raise NoteConflict(f"{target.name} 已发生变化，请保留草稿并重新读取")


def _check_note_delete_target(target: Path) -> None:
    # 只保护真正的数据目录（SQLite 所在），而非工作区内任何名为 data 的目录
    from core.path import ConfigPaths
    data_dir = Path(ConfigPaths.SQLITE_DB).resolve().parent
    if target.is_relative_to(data_dir):
        raise ValueError("不允许删除数据目录下的文件")


def delete_memory_file(file_path: str, *, expected_revision: str | None = None) -> bool:
    """删除指定 MD 便签文件，返回是否成功。不允许删除数据库目录下的文件。"""
    target = resolve_memory_file(file_path)
    _check_note_delete_target(target)
    with _note_write_guard(target):
        if expected_revision is not None:
            _check_note_revision(target, _note_snapshot(target)[1], expected_revision)
        if not target.exists():
            return False
        target.unlink()
    _schedule_file_resync(target)
    return True


def read_memory_file(file_path: str) -> str:
    """读取指定记忆文件的内容。"""
    target = resolve_memory_file(file_path)
    if not target.exists():
        return ""
    return target.read_text(encoding="utf-8")


def write_memory_file(file_path: str, content: str) -> int:
    """写入指定记忆文件（原子写入），返回行数。"""
    write_note_snapshot(file_path, content)
    return content.count("\n") + 1


def write_note_snapshot(file_path: str, content: str, *, expected_revision: str | None = None,
                        only_if_changed: bool = False) -> str:
    """在同一临界区核对所见修订、保护受管块并提交新正文，返回写入的修订。"""
    target = resolve_memory_file(file_path)
    with _note_write_guard(target):
        existing, revision = _note_snapshot(target)
        _check_note_revision(target, revision, expected_revision)
        if only_if_changed and content == existing:
            return revision
        _assert_managed_blocks_intact(existing, content)
        _atomic_write(target, content)
        return _note_revision(target, content.encode("utf-8"))


def append_to_memory_file(file_path: str, content: str) -> int:
    """在指定记忆文件末尾追加内容，返回追加后的总行数。文件不存在时自动创建。"""
    target = resolve_memory_file(file_path)
    with _note_write_guard(target):
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        if existing and not existing.endswith("\n"):
            existing += "\n"
        new_content = existing + content
        _atomic_write(target, new_content)
    return new_content.count("\n") + 1


def patch_memory_file_content(
    file_path: str, old_text: str, new_text: str, replace_all: bool = False
) -> Dict[str, int]:
    """在记忆文件中进行字符串查找替换。

    返回包含 replaced（实际替换次数）和 total_occurrences（原始匹配总数）的字典。
    old_text 不存在时抛出 ValueError。
    """
    target = resolve_memory_file(file_path)
    if not target.exists():
        raise FileNotFoundError(f"{file_path} 不存在")
    with _note_write_guard(target):
        content = target.read_text(encoding="utf-8")
        total = content.count(old_text)
        if total == 0:
            raise ValueError("未找到目标文本，替换失败")
        if replace_all:
            new_content = content.replace(old_text, new_text)
            replaced = total
        else:
            new_content = content.replace(old_text, new_text, 1)
            replaced = 1
        _assert_managed_blocks_intact(content, new_content)
        _atomic_write(target, new_content)
    return {"replaced": replaced, "total_occurrences": total}


def edit_file_lines(
    file_path: str, start_line: int, end_line: int, new_content: str
) -> Dict[str, int]:
    """替换或插入记忆文件中指定行范围（1-indexed，闭区间）的内容。

    start_line = end_line + 1 时为纯插入模式（在 end_line 行后插入，不替换任何行）。
    new_content 为空字符串时删除该行范围。end_line 为 -1 时表示文件最后一行。
    返回包含 total_lines（修改后总行数）的字典。
    """
    target = resolve_memory_file(file_path)
    if not target.exists():
        raise FileNotFoundError(f"{file_path} 不存在")
    # 读-改-写全程持守卫锁：心跳线程的追加不会被整文件覆写冲掉
    with _note_write_guard(target):
        lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
        total = len(lines)
        if end_line < 0:
            end_line = total
        start_line = max(1, start_line)
        end_line = min(end_line, total)
        if start_line > end_line + 1:
            raise ValueError(f"start_line ({start_line}) 超出有效范围（end_line={end_line}）")
        replacement: list[str] = []
        if new_content:
            if not new_content.endswith("\n"):
                new_content += "\n"
            replacement = new_content.splitlines(keepends=True)
        new_lines = lines[: start_line - 1] + replacement + lines[end_line:]
        new_text = "".join(new_lines)
        _assert_managed_blocks_intact("".join(lines), new_text)
        _atomic_write(target, new_text)
    return {"total_lines": len(new_lines)}


# ------------------------------------------------------------------
# 段落级操作（Markdown 标题锚定）
# ------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s")


def _parse_sections(content: str) -> list[dict]:
    """解析 Markdown 标题结构。

    返回每个标题段落的 dict：heading（标题全文）、level（层级 1-6）、
    heading_line（1-indexed）、end_line（段落末行，1-indexed）、content_lines（含标题行数）。
    段落范围从标题行到下一个同级或更高级标题前一行（或文件末尾）。
    """
    lines = content.splitlines()
    total = len(lines)
    sections: list[dict] = []
    for i, line in enumerate(lines):
        m = _HEADING_RE.match(line)
        if m:
            sections.append({
                "heading": line.strip(),
                "level": len(m.group(1)),
                "heading_line": i + 1,
                "end_line": total,
            })
    for i, sec in enumerate(sections):
        for j in range(i + 1, len(sections)):
            if sections[j]["level"] <= sec["level"]:
                sec["end_line"] = sections[j]["heading_line"] - 1
                break
        sec["content_lines"] = sec["end_line"] - sec["heading_line"] + 1
    return sections


def _find_section(
    sections: list[dict], heading: str
) -> tuple[Optional[dict], int]:
    """在段落列表中查找匹配标题，返回 (首个匹配的段落 info, 匹配总数)。"""
    matches = [s for s in sections if s["heading"] == heading]
    return (matches[0] if matches else None, len(matches))


def view_file_outline(file_path: str) -> dict:
    """获取记忆文件的 Markdown 标题大纲（仅标题行，不含正文）。"""
    target = resolve_memory_file(file_path)
    if not target.exists():
        raise FileNotFoundError(f"{file_path} 不存在")
    content = target.read_text(encoding="utf-8")
    sections = _parse_sections(content)
    total_lines = content.count("\n") + 1 if content else 0
    return {
        "total_lines": total_lines,
        "outline": [
            {
                "heading": s["heading"],
                "level": s["level"],
                "line": s["heading_line"],
                "content_lines": s["content_lines"],
            }
            for s in sections
        ],
    }


def read_section_content(file_path: str, heading: str) -> dict:
    """按标题读取段落。返回 body（不含标题行）和带行号的 view（含标题行）。"""
    target = resolve_memory_file(file_path)
    if not target.exists():
        raise FileNotFoundError(f"{file_path} 不存在")
    file_content, revision = _note_snapshot(target)
    sections = _parse_sections(file_content)
    sec, count = _find_section(sections, heading)
    if sec is None:
        raise ValueError(f"未找到段落 '{heading}'")
    all_lines = file_content.splitlines()
    heading_line: int = sec["heading_line"]
    end_line: int = sec["end_line"]
    body = "\n".join(all_lines[heading_line:end_line])
    section_text = "\n".join(all_lines[heading_line - 1:end_line])
    view = _with_line_numbers(section_text, start=heading_line)
    result: dict = {
        "heading": heading,
        "start_line": heading_line,
        "end_line": end_line,
        "content": body,
        "view": view,
    }
    if topic_path(file_path):
        result["revision"] = revision
    if count > 1:
        result["hint"] = f"存在 {count} 个同名段落，当前为第 1 个"
    return result


def write_section_content(
    file_path: str, heading: str, content: str, after: str = "", *, expected_revision: str | None = None
) -> dict:
    """替换或创建指定标题段落的内容。

    heading 存在时替换其 body（保留标题行），after 参数被忽略。
    heading 不存在时创建新段落；after 指定插入位置锚点，为空则追加到文件末尾。
    """
    target = resolve_memory_file(file_path)
    with _note_write_guard(target):
        if not target.exists():
            raise FileNotFoundError(f"{file_path} 不存在")
        file_content, revision = _note_snapshot(target)
        _check_note_revision(target, revision, expected_revision)
        sections = _parse_sections(file_content)
        lines = file_content.splitlines(keepends=True)
        sec, count = _find_section(sections, heading)
        if sec is not None:
            heading_line: int = sec["heading_line"]
            end_line: int = sec["end_line"]
            body_lines: list[str] = []
            if content:
                if not content.endswith("\n"):
                    content += "\n"
                body_lines = content.splitlines(keepends=True)
            new_lines = lines[:heading_line] + body_lines + lines[end_line:]
            new_text = "".join(new_lines)
            _assert_managed_blocks_intact(file_content, new_text)
            _atomic_write(target, new_text)
            return {
                "action": "replaced",
                "heading": heading,
                "total_lines": len(new_lines),
                "duplicates": count - 1,
            }
        if content:
            if not content.endswith("\n"):
                content += "\n"
            new_block = f"{heading}\n{content}"
        else:
            new_block = f"{heading}\n"
        new_block_lines = new_block.splitlines(keepends=True)
        if after:
            anchor, _ = _find_section(sections, after)
            if anchor is None:
                raise ValueError(f"after 锚点段落 '{after}' 未找到")
            insert_pos: int = anchor["end_line"]
            if lines and insert_pos <= len(lines) and not lines[insert_pos - 1].endswith("\n"):
                lines[insert_pos - 1] += "\n"
            new_lines = lines[:insert_pos] + ["\n"] + new_block_lines + lines[insert_pos:]
        else:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            new_lines = lines + ["\n"] + new_block_lines
        _atomic_write(target, "".join(new_lines))
        return {"action": "created", "heading": heading, "total_lines": len(new_lines)}


def delete_section_content(file_path: str, heading: str) -> dict:
    """删除指定标题段落（含标题行和全部内容）。"""
    target = resolve_memory_file(file_path)
    with _note_write_guard(target):
        if not target.exists():
            raise FileNotFoundError(f"{file_path} 不存在")
        file_content = target.read_text(encoding="utf-8")
        sections = _parse_sections(file_content)
        sec, count = _find_section(sections, heading)
        if sec is None:
            raise ValueError(f"未找到段落 '{heading}'")
        lines = file_content.splitlines(keepends=True)
        heading_line: int = sec["heading_line"]
        end_line: int = sec["end_line"]
        new_lines = lines[:heading_line - 1] + lines[end_line:]
        new_text = "".join(new_lines)
        _assert_managed_blocks_intact(file_content, new_text)
        _atomic_write(target, new_text)
        result: dict = {
            "deleted_lines": end_line - heading_line + 1,
            "total_lines": len(new_lines),
        }
        if count > 1:
            result["hint"] = f"还有 {count - 1} 个同名段落未删除"
        return result


def consolidate_heartbeat(max_entries: Optional[int] = None) -> int:
    """整理 heartbeat.md，保留最近 max_entries 条记录。返回裁剪的条目数。"""
    if max_entries is None:
        try:
            from agent.config import get_config_provider
            max_entries = get_config_provider().mind.heartbeat_max_entries
        except Exception:
            max_entries = 50

    # 与 heartbeat.log 的 append/write 共用同一把锁，避免读-改-写竞态丢日志
    from agent.heartbeat.log import heartbeat_log_lock

    with heartbeat_log_lock():
        heartbeat_path = get_memory_dir() / "heartbeat.md"
        if not heartbeat_path.exists():
            return 0

        text = heartbeat_path.read_text(encoding="utf-8")
        blocks = text.split("\n### ")
        if len(blocks) <= max_entries + 1:
            return 0

        header = blocks[0]
        kept = blocks[-max_entries:]
        trimmed = len(blocks) - 1 - max_entries
        new_text = header + "\n### " + "\n### ".join(kept)
        _atomic_write(heartbeat_path, new_text)
    log(f"heartbeat.md 整理: 裁剪 {trimmed} 条旧记录", tag="思维")
    return trimmed


_NOTES_EMPTY_HINT = (
    "[个人笔记/便签记忆]\n"
    "你的便签记忆目前为空。\n"
    "便签是你跨对话持久保存信息的笔记本，用于记录计划和关键记忆。\n"
    "当你在对话中获知重要信息时，请主动使用 write_notes 工具记录，例如：\n"
    "  - 主人的身份、喜好、习惯\n"
    "  - 待办计划、任务进度、阶段性目标\n"
    "  - 重要事件、里程碑、经验总结\n"
    "便签采用 Markdown 格式，建议用 ## 标题分类归档。\n"
    "也可以使用 write_memory_file 将内容写入 memory/ 目录下的分类文件中。"
)


def build_static_guide() -> str:
    """构建静态指南内容（归入 stable 层，对话内冻结）。

    包含 memory.md 中「当前状态」标题之前的文档（铁律/架构/使用原则），
    以及 skills.md 的常用工作流。这些内容在运行期间极少变化。
    """
    content = load_notes_content()
    if not content.strip():
        return ""
    # 以「当前状态」标题为分界，前半部分为静态指南
    static_part, _ = _split_at_status_heading(content)
    static_part = static_part.strip()
    # skills.md 工作流手册
    try:
        skills_text = get_skills_note_path().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        skills_text = ""
    parts = [p for p in (static_part, skills_text) if p]
    return "\n\n".join(parts)


def build_dynamic_notes() -> str:
    """构建动态便签内容（归入 context 层，便签编辑时重建）。

    包含 memory.md 中「# 当前状态」之后的全部内容，
    经 _smart_truncate_notes 按预算裁剪。

    全部 AUTO 受管区块（memory-status / heartbeat-status 等心跳维护的计数）
    被剥离——它们随心跳周期性变化，留在 context 层会击穿其后的摘要与历史
    缓存前缀；各区块由对应 builder 单独注入尾部动态区。
    """
    content = load_notes_content()
    if not content.strip():
        return ""
    # 以「当前状态」标题为分界，后半部分为动态内容
    _, dynamic_part = _split_at_status_heading(content)
    dynamic_part = _strip_managed_blocks(dynamic_part)
    if not dynamic_part.strip():
        return ""
    from core.config import get_config_int
    return _smart_truncate_notes(
        dynamic_part, get_config_int("notes_inject_max_chars", 6000),
    )


def _strip_managed_blocks(text: str) -> str:
    """移除全部系统受管区块（含标记行）——它们经 status 族单独注入尾部动态区。"""
    return _MANAGED_BLOCK_RE.sub("", text).strip()


def build_memory_status_block() -> str:
    """提取 AUTO:memory-status 区块内容（尾部动态区独立注入用）。"""
    body = read_managed_block("memory-status")
    if not body:
        return ""
    return f"[记忆系统状态]（心跳维护；计数与审计明细经 memory_stats 查看）\n{body}"


def build_heartbeat_status_block() -> str:
    """提取 AUTO:heartbeat-status 区块内容（尾部动态区独立注入用）。"""
    body = read_managed_block("heartbeat-status")
    if not body:
        return ""
    return (
        "[心跳与任务态势]（心跳维护快照；任务明细经 list_tasks / task_history 查看，"
        "工作日志经 get_heartbeat_log 查看；任务与调度的增改经 create_task / "
        "update_task / set_task_schedule / execute_task 操作）\n" + body
    )


def build_file_index_block() -> str:
    """构建文件索引 + 生命周期提示（归入 context 层）。"""
    file_index = note_directory(get_memory_dir(), exclude_note_dirs=reference_note_dirs())
    if not file_index:
        return ""
    from core.config import get_config_int
    retention = get_config_int("notes_events_retention_days", 30)
    lifecycle_hint = (
        f"[便签生命周期] events/ 日期便签超过 {retention} 天会自动提炼进"
        "数据库长期记忆后删除；有长期价值的事实请及时用 memorize 记录，"
        "常青知识请维护在主便签或知识文件中，不要只留在日期便签里。"
    )
    return f"{file_index}\n{lifecycle_hint}"


def build_notes_empty_hint() -> str:
    """空便签时的引导提示。"""
    return _NOTES_EMPTY_HINT


def register_notes_tools(memory_dir: Optional[Path] = None) -> None:
    """注入记忆数据目录并批量注册便签工具。"""
    global _memory_dir
    _memory_dir = memory_dir
    # 目录整理：散落的日期/群文件迁移到 events/ groups/ 子目录（幂等）
    try:
        migrate_memory_layout()
    except Exception as e:
        log(f"记忆目录迁移失败: {e}", "WARNING", tag="记忆")
    count = activate_group("notes", "便签记忆 - 计划与关键记忆的持久化笔记本（支持多文件）")
    log(f"便签记忆工具已注册 ({count} 个) -> {get_memory_dir()}", tag="思维")


# ------------------------------------------------------------------
# 工具实现（带异步锁保护写入）
# ------------------------------------------------------------------

@deferred_tool(
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "读取主便签记忆（memory/memory.md）的全部内容。"
        "主便签超过全量上限时会被拒绝，改经 read_memory_file 分段读取。"
        "返回两个字段：content（原始内容，用于 write_notes/patch_memory_file 的写回）"
        "和 view（带行号的显示内容，用于 edit_memory_lines 定位行号）。"
        "对文件做精确修改时，old_text 和写回内容必须来自 content 字段，不要包含 view 中的行号前缀。"
    ),
)
async def read_notes() -> str:
    """读取主便签记忆的全部内容。"""
    try:
        content = load_notes_content()
        if not content:
            return json.dumps(
                {"content": "", "message": "便签为空，还没有记录任何内容"},
                ensure_ascii=False,
            )
        if len(content) > _FULL_READ_MAX_CHARS:
            return tool_error(
                f"主便签共 {len(content)} 字符，超过全量读取上限（{_FULL_READ_MAX_CHARS} 字符）",
                cause=ErrorCause.PARAM, retryable=False,
                hint='用 read_memory_file(file_path="memory/memory.md", ...) 经 offset/limit '
                     "或 tail_lines 分段读取；局部修改用 patch_memory_file / edit_memory_lines",
            )
        return json.dumps(
            {"content": content, "view": _with_line_numbers(content)},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="读取便签")


@deferred_tool(
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "覆写主便签记忆（memory/memory.md）的全部内容。"
        "需要整体修改时，先用 read_notes 获取 content 字段（原始内容），在其基础上修改后整体写回。"
        "不要将 view 字段（带行号前缀的内容）写入文件。"
    ),
)
async def write_notes(content: str) -> str:
    """覆写主便签记忆的全部内容。

    Args:
        content: 要写入的完整 Markdown 内容
    """
    try:
        save_notes_content(content)
        lines = content.count("\n") + 1
        log(f"便签更新: {lines} 行", tag="思维")
        return json.dumps(
            {"ok": True, "message": f"便签已更新（{lines} 行）"},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="写入便签")


@deferred_tool(
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "列出所有 Markdown 便签文件（memory/*.md）及其行数。"
        "【注意】这里只列出 MD 便签文件，不包含数据库长期记忆。"
        "数据库长期记忆（语义/事件/实体/反思/永久记忆）请使用 memory 分组的工具："
        "recall（语义搜索）、memory_index（浏览标签）、memory_deep_search（分页查看所有记忆）。"
    ),
)
async def list_memory_files() -> str:
    """列出所有 MD 便签文件（不含数据库记忆）。"""
    try:
        files = list_all_memory_files()
        return json.dumps({
            "note": "以下为 Markdown 便签文件，数据库长期记忆请用 recall/memory_index 工具查询",
            "count": len(files),
            "files": files,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出便签文件")


async def _note_read_result(payload: dict[str, Any], start: int, end: int) -> str:
    """向主动读取的便签补充可打开的原件，导航不可用时仍交付原文。"""
    content = payload["content"]
    first = start + int("heading" in payload)
    masked, claims = mask_conclusions(payload["path"], content, first)
    if not claims and not has_domain_links(content):
        return json.dumps(payload, ensure_ascii=False)
    from .tools import memory_tools_port

    deps = memory_tools_port.get() if memory_tools_port.bound else None
    pins: dict[int, tuple[int, int]] = {}
    if claims:
        facts = await read_topic_evidence(deps.store.references if deps else None, claims)
        for claim in claims:
            for mid, _ in claim.pins:
                if mid in facts.versions and len(pins) < 2:
                    pins.setdefault(mid, (claim.line, facts.versions[mid]))
        stale = {c.line for c in claims if not c.reusable(facts)}
        payload["conclusions"] = [c.evidence_status(facts) for c in claims]
        if stale:
            safe_lines = masked.split("\n")
            content = "\n".join(safe_lines[i] if first + i in stale else line
                                for i, line in enumerate(content.split("\n")))
            payload["content"] = content
            view = payload["heading"] + "\n" + content if "heading" in payload else content
            payload["view"] = _with_line_numbers(view, start)
            payload["review_hint"] = ("旧结论能否沿用以 can_reuse_conclusion 为准。原稿已保留。"
                                      "有 review_references 时先打开新原件，与 linked_sources 核对主体、环境和生效时间。手写旁注和现版摘录都不能反推旧稿。询问只读。"
                                      "unavailable_for_public_conclusion 只表示依据当前不可用于共享专题，"
                                      "其内容、原因及是否仍存均不据此推断或披露。")
    if pins or has_domain_links(content):
        from core.conversation_scope import current_scope

        payload["open_reference"] = "linked_sources 中的摘录直接来自原件；其他链接可用 navigate_memory(reference=完整链接) 打开。"
        navigation = deps.navigation if deps else None
        if navigation is not None:
            try:
                async with asyncio.timeout(.5):
                    resources = await navigation.note_window(payload["path"], content, start, end, current_scope(), public_pins=pins)
                if resources:
                    payload["linked_sources"] = resources
            except Exception as exc:
                log(f"便签原件预览暂不可读：{type(exc).__name__}", "DEBUG", tag="记忆")
    return json.dumps(payload, ensure_ascii=False)


@deferred_tool(
    name="read_memory_file", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "读取 memory/ 下的便签。file_path 只传路径；用召回的 note_section_line 或起始行作 offset，按 limit 回读该节。"
        "默认读全文，大文件分段读；取末尾用 tail_lines，与 offset/limit 互斥。"
        "view 带真实行号，供 edit_memory_lines 定位；old_text 和写回正文取自 content。普通项目文件用 read_file。"
    ),
)
async def _tool_read_memory_file(
    file_path: str, offset: int = 0, limit: int = 0, tail_lines: int = 0
) -> str:
    """读取指定记忆文件的内容（默认全量；offset/limit 窗口分段；tail_lines 取尾部）。

    Args:
        file_path: 文件路径，如 memory/memory.md、memory/reflections.md
        offset: 起始行号（从 1 开始），0 表示从头读取
        limit: 最多读取行数，0 表示读到文件尾（窗口超读取预算时保留起点侧）
        tail_lines: 读取末尾 N 行（与 offset/limit 互斥；窗口超读取预算时保留最新侧）
    """
    try:
        offset, limit, tail_lines = int(offset), int(limit), int(tail_lines)
    except (TypeError, ValueError):
        return tool_error("offset/limit/tail_lines 必须是整数", cause=ErrorCause.PARAM, retryable=False)
    if offset < 0 or limit < 0 or tail_lines < 0:
        return tool_error("offset/limit/tail_lines 不能为负数", cause=ErrorCause.PARAM, retryable=False)
    if tail_lines and (offset or limit):
        return tool_error(
            "tail_lines 与 offset/limit 互斥，只能选一种分段方式",
            cause=ErrorCause.PARAM, retryable=False,
        )
    if not file_path.lower().endswith(".md"):
        return tool_error(
            "记忆文件只接受 .md 便签路径，当前路径不是便签文件",
            cause=ErrorCause.PARAM, retryable=False,
            hint="普通工作区文件请用 read_file；未出现在工具列表时先通过 list_entity_methods 查找。不要用便签工具重试。",
            file_path=file_path,
        )
    try:
        file_path = _note_key(file_path)
        meta = {}
        if topic_path(file_path):
            content, revision = read_note_snapshot(file_path)
            meta["revision"] = revision
        else:
            content = read_memory_file(file_path)
        if not content:
            return json.dumps({**meta, "content": "", "message": f"{file_path} 为空或不存在"}, ensure_ascii=False)
        lines = content.splitlines()
        total = len(lines)
        if not (offset or limit or tail_lines):
            if len(content) > _FULL_READ_MAX_CHARS:
                return tool_error(
                    f"{file_path} 共 {total} 行 / {len(content)} 字符，"
                    f"超过全量读取上限（{_FULL_READ_MAX_CHARS} 字符）",
                    cause=ErrorCause.PARAM, retryable=False,
                    hint="用 offset/limit 分段读取，或 tail_lines 取尾部（如 tail_lines=50）",
                    total_lines=total,
                )
            return await _note_read_result({**meta, "path": file_path, "total_lines": total,
                                            "content": content, "view": _with_line_numbers(content)}, 1, total)
        keep_tail = tail_lines > 0
        if keep_tail:
            start = max(1, total - tail_lines + 1)
            window = lines[start - 1:]
        else:
            start = offset or 1
            if start > total:
                return tool_error(
                    f"offset {start} 超出文件范围（共 {total} 行）",
                    cause=ErrorCause.PARAM, retryable=False, total_lines=total,
                )
            end = total if limit == 0 else min(total, start - 1 + limit)
            window = lines[start - 1:end]
        window, dropped = _apply_window_budget(window, keep_tail)
        if not window:
            return tool_error(
                "目标行单行长度超过窗口读取预算，无法用行窗口读取",
                cause=ErrorCause.PARAM, retryable=False,
            )
        if keep_tail:
            start += dropped
        payload: Dict[str, Any] = {
            **meta,
            "path": file_path, "total_lines": total,
            "offset": start, "limit": len(window),
            "content": "\n".join(window),
            "view": _with_line_numbers("\n".join(window), start),
        }
        if dropped:
            payload["note"] = (
                f"窗口超出读取预算，已裁掉 {dropped} 行（保留{'最新' if keep_tail else '起点'}侧）"
            )
        return await _note_read_result(payload, start, start + len(window) - 1)
    except ValueError as e:
        return error_from_exception(
            e, action="读取记忆文件",
            hint="便签路径请从 list_memory_files 获取；普通项目文件请用 read_file，不要用 .. 拼接便签路径。",
        )
    except Exception as e:
        return error_from_exception(e, action="读取记忆文件")


@deferred_tool(
    name="write_memory_file", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "写入或编辑 MD 便签文件（完整覆写）。文件不存在时自动创建。"
        "专题便签按标题分节，已有的长期事实可用检索或写入返回的 mem:ID 引用，便于核对当前版本。"
        "需要整体修改时，先用 read_memory_file 获取 content 字段（原始内容），在其基础上修改后写回。"
        "不要将 view 字段（带行号前缀的内容）写入文件。"
    ),
)
async def _tool_write_memory_file(file_path: str, content: str) -> str:
    """写入或编辑 MD 便签文件（完整覆写）。

    Args:
        file_path: 文件路径，如 memory/reflections.md、memory/entities.md
        content: 要写入的完整 Markdown 内容（覆写整个文件）
    """
    try:
        lines = write_memory_file(file_path, content)
        log(f"记忆文件更新: {file_path} ({lines} 行)", tag="思维")
        return json.dumps(
            {"ok": True, "path": file_path, "message": f"文件已写入（{lines} 行）"},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="写入记忆文件")


@deferred_tool(
    name="delete_memory_file", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "删除指定的 MD 便签文件。仅限 .md 文件，不允许删除 data/ 目录下的数据库文件。"
        "删除不可撤销，建议先用 read_memory_file 确认内容后再删除。"
    ),
)
async def _tool_delete_memory_file(file_path: str) -> str:
    """删除指定 MD 便签文件。

    Args:
        file_path: 文件路径，如 memory/reflections.md（不可删除 data/ 目录下的文件）
    """
    try:
        removed = delete_memory_file(file_path)
        if removed:
            log(f"记忆文件已删除: {file_path}", tag="思维")
            return json.dumps({"ok": True, "path": file_path, "message": "文件已删除"}, ensure_ascii=False)
        return tool_error(f"文件 {file_path} 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
    except Exception as e:
        return error_from_exception(e, action="删除记忆文件")


@deferred_tool(
    name="append_memory_file", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "在 MD 便签文件末尾追加内容，文件不存在时自动创建。"
        "适合新增条目、追加段落，无需读取整个文件，是最安全的写入方式。"
    ),
)
async def _tool_append_memory_file(file_path: str, content: str) -> str:
    """在 MD 便签文件末尾追加内容。

    Args:
        file_path: 文件路径，如 memory/memory.md、memory/reflections.md
        content: 要追加的 Markdown 内容（自动在前一行末尾补换行符）
    """
    try:
        total_lines = append_to_memory_file(file_path, content)
        log(f"记忆文件追加: {file_path} (共 {total_lines} 行)", tag="思维")
        return json.dumps(
            {"ok": True, "path": file_path, "message": f"内容已追加（当前共 {total_lines} 行）"},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="追加记忆文件")


@deferred_tool(
    name="patch_memory_file", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "在 MD 便签文件中进行精确字符串替换。"
        "old_text 必须来自 read_memory_file 返回的 content 字段（原始内容），"
        "不能使用 view 字段中带行号前缀的文本，否则匹配会失败。"
        "replace_all=true 时替换所有匹配，默认只替换第一处。"
    ),
)
async def _tool_patch_memory_file(
    file_path: str, old_text: str, new_text: str, replace_all: bool = False
) -> str:
    """在 MD 便签文件中进行精确字符串替换。

    Args:
        file_path: 文件路径，如 memory/memory.md
        old_text: 要被替换的原始文本（必须能在文件中精确匹配）
        new_text: 替换后的新文本（可为空字符串，表示删除 old_text）
        replace_all: 是否替换所有匹配项，默认 false（只替换第一处）
    """
    try:
        result = patch_memory_file_content(file_path, old_text, new_text, replace_all)
        log(f"记忆文件替换: {file_path} 替换 {result['replaced']} 处", tag="思维")
        hint = f"（文件中共有 {result['total_occurrences']} 处匹配）" if result["total_occurrences"] > 1 else ""
        return json.dumps(
            {"ok": True, "path": file_path, "replaced": result["replaced"], "message": f"替换完成{hint}"},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="替换记忆文件内容")


@deferred_tool(
    name="edit_memory_lines", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "按行号范围替换或插入 MD 便签文件中的内容（1-indexed，闭区间）。"
        "行号来自 read_memory_file/read_section 返回的 view 字段。"
        "new_content 为空字符串时删除该行范围；end_line=-1 表示文件最后一行。"
        "纯插入模式：设 start_line=N+1, end_line=N 可在第 N 行后插入而不替换任何行。"
        "连续多次行编辑时行号会变化，建议每次操作后重新读取。"
    ),
)
async def _tool_edit_memory_lines(
    file_path: str, start_line: int, end_line: int, new_content: str
) -> str:
    """按行号范围替换或插入 MD 便签文件中的内容。

    Args:
        file_path: 文件路径，如 memory/memory.md
        start_line: 起始行号（1-indexed）；纯插入时设为 end_line+1
        end_line: 结束行号（1-indexed，含）；-1 表示最后一行
        new_content: 替换/插入内容（多行用 \\n 分隔；空字符串表示删除该行范围）
    """
    try:
        result = edit_file_lines(file_path, start_line, end_line, new_content)
        is_insert = end_line >= 0 and start_line > end_line
        if is_insert:
            pos = "文件开头" if end_line == 0 else f"第 {end_line} 行后"
            msg = f"在{pos}插入（当前共 {result['total_lines']} 行）"
        else:
            msg = f"第 {start_line}~{end_line} 行已替换（当前共 {result['total_lines']} 行）"
        log(f"记忆文件行编辑: {file_path} {msg}", tag="思维")
        return json.dumps(
            {"ok": True, "path": file_path, "total_lines": result["total_lines"], "message": msg},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="编辑记忆文件行")


# ------------------------------------------------------------------
# 段落级工具（基于 Markdown 标题锚定）
# ------------------------------------------------------------------

@deferred_tool(
    name="view_memory_outline", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "查看 MD 便签文件的 Markdown 标题大纲（仅标题行和行号，不含正文）。"
        "适合先浏览文件结构再决定读取/编辑哪个段落，大幅节省 token 消耗。"
    ),
)
async def _tool_view_memory_outline(file_path: str) -> str:
    """查看 MD 便签文件的标题大纲。

    Args:
        file_path: 文件路径，如 memory/memory.md
    """
    try:
        result = view_file_outline(file_path)
        return json.dumps({"ok": True, "path": file_path, **result}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查看记忆文件大纲")


@deferred_tool(
    name="read_section", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "按 Markdown 标题读取 MD 便签文件中的指定段落。"
        "heading 参数需包含 # 号，如 '## 待办事项'、'### 2025-03'。"
        "返回 content（段落 body 原始内容，不含标题行）和 view（含标题行的带行号显示）。"
        "建议先用 view_memory_outline 查看标题列表。"
    ),
)
async def _tool_read_section(file_path: str, heading: str) -> str:
    """按标题读取指定段落。

    Args:
        file_path: 文件路径，如 memory/memory.md
        heading: Markdown 标题全文（含 # 号），如 '## 待办事项'
    """
    try:
        file_path = _note_key(file_path)
        result = read_section_content(file_path, heading)
        return await _note_read_result({"ok": True, "path": file_path, **result}, result["start_line"], result["end_line"])
    except Exception as e:
        return error_from_exception(e, action="读取段落")


async def _write_topic_conclusion(file_path: str, heading: str, conclusion: str, evidence: str,
                                 expected_revision: str) -> dict[str, Any]:
    """在所见便签和公开依据的同一修订上更新工作结论。"""
    from .tools import memory_tools_port

    key = _note_key(file_path)
    if not topic_path(key):
        raise ValueError("工作结论只用于 topics/ 和 projects/ 专题便签")
    content, revision = read_note_snapshot(key)
    _check_note_revision(resolve_memory_file(key), revision, expected_revision)
    statement = conclusion.strip()
    pins = parse_pins(evidence)
    if not statement and evidence.strip():
        raise ValueError("撤下结论时依据也应留空")
    updated = replace_conclusion(content, heading, statement, evidence.strip())
    if statement and not memory_tools_port.bound:
        raise ValueError("记忆库未就绪，请稍后核对原件")
    guard = memory_tools_port.get().store.references.guard_fact_versions(dict(pins)) if statement else contextlib.nullcontext()
    async with guard:
        revision = write_note_snapshot(key, updated, expected_revision=revision, only_if_changed=True)
    return {"action": "conclusion", "heading": heading, "revision": revision, "changed": updated != content}


@deferred_tool(
    name="write_section", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "按完整 Markdown 标题替换或新建便签段落，after 指定新段落位置。"
        "保存常用专题结论时，传 evidence 和所见便签 expected_revision，只更新该小节的结论行，保留手写正文和子标题。"
    ),
)
async def _tool_write_section(
    file_path: str, heading: str, content: str, after: str = "",
    evidence: str | None = None, expected_revision: str | None = None,
) -> str:
    """替换指定段落，或仅维护其版本化工作结论。

    Args:
        file_path: 便签路径；工作结论限 memory/topics/ 和 memory/projects/。
        heading: 包含 # 的完整标题。
        content: 段落正文；维护结论时为一行结论。
        after: 普通新段落的插入锚点，默认为文件末尾。
        evidence: 维护结论时传一至四个已核对的 mem:ID@v版本，以空格分隔；与 content 同时留空可撤下该行。
        expected_revision: read_memory_file 或 read_section 所见的便签修订，维护结论时必填。
    """
    try:
        if evidence is not None:
            if not expected_revision or after:
                raise ValueError("请提供所见便签的 expected_revision，并以 heading 定位工作结论")
            result = await _write_topic_conclusion(file_path, heading, content, evidence, expected_revision)
            return json.dumps({"ok": True, "path": file_path, **result}, ensure_ascii=False)
        result = write_section_content(file_path, heading, content, after, expected_revision=expected_revision)
        action = "替换" if result["action"] == "replaced" else "创建"
        log(f"记忆段落{action}: {file_path} [{heading}] -> 共 {result['total_lines']} 行", tag="思维")
        msg = f"段落 {heading} 已{action}（当前共 {result['total_lines']} 行）"
        return json.dumps({"ok": True, "path": file_path, **result, "message": msg}, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="写入段落")


@deferred_tool(
    name="delete_section", path_resolver=resolve_memory_file,
    group="notes", tags=["always", "core", "heartbeat"], source="mind.notes",
    description=(
        "删除 MD 便签文件中指定标题段落（含标题行和全部内容，包括子标题）。"
        "删除不可撤销。heading 参数需包含 # 号，如 '## 待办事项'。"
    ),
)
async def _tool_delete_section(file_path: str, heading: str) -> str:
    """删除指定标题段落。

    Args:
        file_path: 文件路径，如 memory/memory.md
        heading: 要删除的 Markdown 标题全文（含 # 号），如 '## 待办事项'
    """
    try:
        result = delete_section_content(file_path, heading)
        log(f"记忆段落删除: {file_path} [{heading}] 删除 {result['deleted_lines']} 行", tag="思维")
        msg = f"段落 {heading} 已删除（{result['deleted_lines']} 行，当前共 {result['total_lines']} 行）"
        return json.dumps(
            {"ok": True, "path": file_path, **result, "message": msg},
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="删除段落")
