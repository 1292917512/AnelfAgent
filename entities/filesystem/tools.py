"""操作系统实体 — 文件操作 + Shell/Python 执行。

文件路径操作受沙箱保护，默认限制在 workspace/ 目录下。
沙箱通过 app_config.json 中的 workspace_root 和 sandbox_enabled 配置。

edit_file/read_file/write_file 的编辑安全语义：
read-before-write、正文冲突检查、弯引号容忍匹配、行尾往返。

Model Experience（文件读取基线）:
- 模型看到什么：显式读取始终返回正文；行窗口或长行的字符窗口给出继续位置，
  同一正文的已读范围累计，写入冲突或编码无法无损往返时返回处理提示，Shell 不建立读取基线。
- token 影响：文件和 Shell 签名只说明操作边界与关键用法，重读增加所请求窗口的正文量，
  每次读取受行数、字节及字符预算约束，恢复提示仅增加数十 token。
- 缓存影响：正文与状态提示仅进入工具结果尾部；工具说明加载后稳定，不逐轮改写前缀。

Model Experience（run_shell_command 便签键空间守卫 + 失败归因 notes）:
- 模型看到什么：命令 token 触碰记忆便签树（便签索引键误作相对路径，或路径解析
  进便签树）时执行前直接拒绝，返回 guard=memory_notes 结构化错误与 notes 工具
  路由指引（不消耗一次执行）；其余失败命令命中归因模式时，结果 notes 附带事实
  陈述（键空间归属、PATH 中的 Python 环境与缺失模块）。前台超时保留已捕获的部分输出和未确认状态。
- token 影响：拦截/失败时 +50~200 字符，部分输出沿用正常截断和落盘上限，属 tool_chain 尾部动态区
- 缓存影响：不触碰任何前缀层（notes 在工具结果内，volatile 语义）

Model Experience（写操作成功结果 location 标注）:
- 模型看到什么：write/edit/append/copy/move/delete/mkdir 的成功结果多一个
  location 键（inside_workspace / outside_workspace），明确本次操作的实际
  落点是否在工作区内（沙箱关闭或审批放行的区外写也能成功，需让 AI 知情）
- token 影响：每次写操作约 +5 token，属 tool_chain 尾部动态区
- 缓存影响：不触碰任何前缀层（工具结果在尾部动态区）

Model Experience（文件发现与路径反馈）:
- 模型看到什么：read_file 与编辑、发现工具及 Shell 一起常驻；搜索回显绝对根目录、
  是否截断，支持搜索目录或指定文件，文件目标不扩大范围；目录列表限制总项数且不递归噪声目录。
- token 影响：读取与发现工具 schema 为固定开销，读取工具约数百 token；路径回执约增 50~200 token。
- 缓存影响：schema/说明在加载后稳定，目录事实只进入工具结果尾部，不逐轮重写前缀。

shell_terminal 保留交互程序，每次仅读取增量，活跃会话在动态区仅报告标识、状态与未读量。
Shell 返回实际命令解释器和前后工作目录（约 5 个额外 token）。Shell 与 Python 超限输出在工具结果中呈现首尾和完整文本路径。每路预览最多约 2000 字符，
只占动态工具结果。Python 超时沿统一错误契约反馈结果未知与状态核查指引。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from core.file_utils import atomic_write_bytes, file_write_lock
from core.python_env import detect_env_manager, shell_python
from core.tool_arguments import argument_error
from entities._command import exit_receipt, expected_codes
from entities._sdk import (
    ErrorCause,
    PresentedToolResult,
    coerce_bool_arg,
    entity,
    error_from_exception,
    get_current_scope,
    tool,
    tool_error,
)
from entities._terminal import Action, Target, command_permission, terminal_tool
from entities.filesystem import edit_utils, file_state, notes_guard
from entities.filesystem.change_events import FileSnapshot, capture_file, emit_file_change
from entities.filesystem.ops_context import track_fs_op
from entities.filesystem.path_feedback import path_error, shell_path_hint

# 顶部导入：shell_background 的配置注册（entity/os 组）随模块加载生效，
# 配置中心启动即可见；惰性导入会让配置项迟到首次后台执行
from entities.filesystem.shell_background import launch_background
from entities.filesystem.text_reader import (
    BinaryContent,
    TextDocument,
    encoding_argument,
    line_start,
    line_window,
    read_text_with_metadata,
)

entity("os", "操作系统 - 文件读写、目录管理、Shell 命令、Python 执行")

# ------------------------------------------------------------------
# 沙箱路径解析
# ------------------------------------------------------------------

_SANDBOX = True


def _load_config() -> None:
    global _SANDBOX
    try:
        from core.config import ConfigManager
        _SANDBOX = ConfigManager.get("sandbox_enabled", True)
    except Exception as e:
        from core.log import log
        log(f"文件系统沙箱配置加载失败: {e}", "DEBUG")


def _ws_root() -> str:
    """workspace 根绝对路径（唯一解析入口：相对配置锚项目根 + 防项目根守卫）。

    所有需要 workspace 根的调用点一律经此获取，禁止各自 abspath 配置原形
    （进程 cwd 基准会造成锚点漂移）。
    """
    from entities.filesystem import paths as _paths
    return _paths.get_workspace_root()


def safe_path(path: str) -> str:
    """解析路径并执行沙箱检查。相对路径基于 workspace_root 解析。

    解析逻辑与权限层共用 entities/filesystem/paths.py（防权限绕过：
    规则匹配的规范化结果与这里完全一致）。
    """
    from entities.filesystem import paths as _paths
    _load_config()
    ws_abs = _ws_root()
    os.makedirs(ws_abs, exist_ok=True)
    resolved = _paths.resolve_workspace_path(path, ws_abs)
    if _SANDBOX and not _paths.check_sandbox(resolved, ws_abs):
        raise ValueError(f"沙箱限制: {path} 不在工作区 ({ws_abs}) 内")
    return resolved


def _location_of(fp: str) -> str:
    """标注解析后路径的工作区归属（inside_workspace / outside_workspace）。

    成功结果中告知 AI 本次操作的实际位置：沙箱关闭或经审批放行的区外
    操作本可成功，AI 需要明确知道"这次写到了工作区外"。判定与沙箱同源
    （paths.check_sandbox，realpath 展开符号链接）。
    """
    from entities.filesystem import paths as _paths
    return "inside_workspace" if _paths.check_sandbox(fp) else "outside_workspace"


# ------------------------------------------------------------------
# 工具长 prompt（经 description 参数完整进入 schema）
# ------------------------------------------------------------------

_READ_FILE_PROMPT = """读取文本，行号前缀（如 12→）之后才是原文。媒体用对应工具（如 recognize_image）。
offset/limit 默认按行；长行改按提示用 offset_unit="char" 续读，默认 4096 字符。
修改前须分段读完同一版本，按回执 offset 继续；截断或落盘预览时减小 limit 读原件。
已在上下文的正文可直接参考，显式重读仍返回正文。"""

_WRITE_FILE_PROMPT = """整体写入，自动建目录。覆盖前须用 read_file 完整读取当前版本，Shell 读取无效。
局部修改优先 edit_file。仅在明确要求时新建文档。"""

_EDIT_FILE_PROMPT = """精确替换，优先用于修改已有文件。先用 read_file 读完整个当前版本，文件变化后重读，Shell 不建立基线。
old_string 须保留原始缩进。新旧文本均不带行号→。匹配不唯一时扩展上下文，全部替换用 replace_all=true。
成功后无需重复读取。仅在明确要求时新建文件或在代码中添加 emoji。"""

_LIST_DIRECTORY_PROMPT = """列举已知目录并返回绝对路径。默认一层，recursive 递归跳过排除目录和符号链接。
最多 200 项，truncated 时缩小 path；只知道名称用 search_files。"""

_SEARCH_FILES_PROMPT = """按名称或内容找文件并返回绝对路径。目录递归；指定文件仅搜自身，仍受 pattern 过滤。
仅知名称时先搜，如 pattern="graph" 可找到 memory/graph。truncated 或 timed_out 时缩小 path/pattern。
按 coverage 核对跳过与失败，零匹配可能尚未搜完。排除目录由 search_exclude_dirs 配置，内容搜索另跳过二进制及 >2MB 文件。"""

_FOREGROUND_TIMEOUT = 120
_SHELL_PROMPT = f"""本机命令，每次独立进程。远端连接用 ssh_exec，交互或保留环境用 shell_terminal。
默认 {'cmd.exe（跨盘 cd /d），可选 cmd/powershell/pwsh' if os.name == 'nt' else '/bin/sh，可选 sh/bash/zsh/pwsh'}，以本机安装为准。
cwd 为本次起点，shell_cwd 为下次目录。初始目录和文件工具基准均为工作区根。前台 cd 可延续（Windows 成功才更新），work_dir 和后台 cd 仅本次生效。沙箱越界重置。
用已确认路径，区外用绝对路径，空格加引号。路径不明或不存在时用 list_directory/search_files 定位。读写用 read_file/edit_file/write_file；memory/*.md 仅用 notes 工具。操作数据库先查表结构。
ok 仅表示退出码符合预期，复合命令核对各步及产物。非零不自动重试。前台默认 {_FOREGROUND_TIMEOUT} 秒，超时先核对部分输出和已发生的操作。
耗时任务用 run_in_background=true，后台超时（默认 1800 秒）只提醒，自行决定是否 terminate_background_task。超长输出落盘后用 read_file 查看。"""


# ------------------------------------------------------------------
# 工具
# ------------------------------------------------------------------

# 读取上限
_READ_MAX_LINES = 2000
_READ_MAX_BYTES = 256 * 1024
_READ_MAX_TOKENS = 25000  # 按 ~4 字符/token 估算
_READ_CHAR_WINDOW = 4096


def _read_for_update(fp: str) -> TextDocument | str:
    """用已展示的编码重新读原文，校验通过才向调用方交付可写文档。"""
    previous = file_state.previous_read(fp)
    if previous is None:
        return tool_error(file_state.READ_REQUIRED, code=6, cause=ErrorCause.STATE, retryable=False, path=fp)
    try:
        document = TextDocument.load(fp, previous.encoding)
    except UnicodeError:
        return tool_error(
            f"无法按 {previous.encoding} 无损读取原文件，未写入。",
            hint="核对文件编码后用 read_file(encoding=...) 完整重读。若文件损坏，请先确认原始字节。",
            code=12, cause=ErrorCause.STATE, retryable=False, path=fp,
        )
    ok, message = file_state.check_writable(fp, document.content)
    if not ok:
        return tool_error(message, code=6, cause=ErrorCause.STATE, retryable=False, path=fp)
    return document


def _save_document(fp: str, document: TextDocument, raw: str) -> str | None:
    """严格编码后原子发布，成功后按实际落盘文本更新基线。调用方持有路径锁。"""
    try:
        data = document.encode(raw)
    except UnicodeError:
        return tool_error(
            f"新增文本无法按原编码 {document.encoding} 无损写入，原文件未改动。",
            hint="检查新增字符，或确认是否需要转换文件编码。",
            cause=ErrorCause.PARAM, retryable=False, path=fp,
        )
    before = FileSnapshot.from_text(document.raw, document.original_size)
    atomic_write_bytes(Path(fp), data)
    file_state.record_write(fp, raw, encoding=document.encoding)
    emit_file_change(fp, before, FileSnapshot.from_text(raw, len(data)))
    return None


def _write_or_append(path: str, content: str, *, append: bool) -> str:
    """同一路径的读取、冲突检查、原子写入和基线更新不可交错。"""
    try:
        fp = safe_path(path)
        with file_write_lock(Path(fp)):
            if os.path.exists(fp):
                document = _read_for_update(fp)
                if isinstance(document, str):
                    return document
            else:
                guard = notes_guard.key_create_guard(path)
                if guard:
                    return guard
                document = TextDocument()
            raw = document.format_insert(content)
            if append:
                raw = document.raw + raw
            error = _save_document(fp, document, raw)
            if error:
                return error
        result: dict[str, Any] = {"ok": True, "path": fp, "location": _location_of(fp)}
        if not append:
            result["size"] = len(content)
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="追加文件内容" if append else "写入文件")


def _add_line_numbers(content: str, start_line: int = 1) -> str:
    """添加行号前缀（格式: 行号→内容）。前缀不是文件内容，编辑时不得包含。"""
    lines = content.split("\n")
    width = len(str(start_line + len(lines) - 1))
    return "\n".join(f"{i:>{width}}→{line}" for i, line in enumerate(lines, start_line))


def _read_receipt(
    fp: str, content: str, start_char: int, end_char: int, numbered: str, output: str, encoding: str,
    *, start_line: int, by_char: bool = False,
) -> str:
    """分页只保留已展示正文的前缀，续读和已读范围都对应原文件。"""
    scope = get_current_scope()
    fragments: dict[str, int] = {}

    def fit(visible: str, limit: int) -> str | None:
        suffix = encoding_argument(encoding)
        width = limit - len(f'\n（已自动截断，可用 offset_unit="char", offset={end_char + 1}{suffix} 继续读取）')
        if width <= 0:
            return None
        end = visible.rfind("\n", 0, width + 1)
        fragment = end < 0
        page = visible[:width if fragment else end]
        if not page or not numbered.startswith(page):
            return None
        lines = page.split("\n")
        if not by_char and not fragment:
            resume = f"offset={start_line + len(lines)}"
        else:
            length = sum(len(line.partition("→")[2]) + 1 for line in lines)
            if fragment:
                length -= 1
                if length <= 0:
                    return None
                fragments[page] = start_char + length
            cursor = min(end_char, start_char + length)
            if cursor == len(content):
                return page
            resume = f'offset_unit="char", offset={cursor + 1}'
        return f"{page}\n（已自动截断，可用 {resume}{suffix} 继续读取）"

    def on_presented(visible: str) -> None:
        if visible == output:
            file_state.record_read(fp, content, read_ranges=((start_char, end_char),), scope=scope, encoding=encoding)
            return
        visible_lines = set(visible.split("\n"))
        cursor = start_char
        ranges = [(start_char, end) for page, end in fragments.items() if page in visible_lines]
        for line in numbered.split("\n"):
            end = min(end_char, cursor + len(line.split("→", 1)[1]) + 1)
            if line in visible_lines:
                ranges.append((cursor, end))
            cursor = end
        file_state.record_read(fp, content, read_ranges=tuple(ranges), scope=scope, encoding=encoding)

    return PresentedToolResult(output, on_presented, fitter=fit)


def _read_character_window(fp: str, content: str, start: int, limit: int, encoding: str) -> str:
    """返回不拆分 Unicode 字符的有界片段，明确后续读取的字符位置。"""
    if start >= max(1, len(content)):
        return tool_error(f"offset {start + 1} 超出文件范围（共 {len(content)} 字符）",
                          cause=ErrorCause.PARAM, retryable=False, path=fp)
    size = min(limit or _READ_CHAR_WINDOW, _READ_MAX_TOKENS * 4)
    body = content[start:start + size].encode("utf-8")[:_READ_MAX_BYTES].decode("utf-8", errors="ignore")
    end = start + len(body)
    start_line = content.count("\n", 0, start) + 1
    numbered = _add_line_numbers(body, start_line)
    note = f"（字符窗口 {start + 1}-{end}，共 {len(content)} 字符；行号对应原文件，首尾行可能为片段"
    if end < len(content):
        note += (f'；继续 read_file(offset_unit="char", offset={end + 1}{encoding_argument(encoding)})'
                 '，limit 可按剩余字符数和输出预算调整')
    note += "）" if content else "；文件存在但内容为空）"
    return _read_receipt(
        fp, content, start, end, numbered, numbered + "\n" + note, encoding, start_line=start_line, by_char=True,
    )


@tool(name="read_file", group="os", tags=["always", "media:file"], concurrency_safe=True, description=_READ_FILE_PROMPT)
@track_fs_op("file_path")
def read_file(file_path: str, offset: int = 0, limit: int = 0, encoding: str = "utf-8",
              offset_unit: Literal["line", "char"] = "line") -> str:
    """读取文本窗口，带原始行号输出；行和字符分页累计建立同一写入基线。

    Args:
        file_path: 文件路径（相对于 workspace 或绝对路径）
        offset: 起始位置（从 1 开始），0 表示从头；单位由 offset_unit 指定
        limit: 最多读取的行数或字符数；0 使用默认窗口
        encoding: 文件编码，默认 utf-8
        offset_unit: line 按行读取；char 按规范化正文的 Unicode 字符读取，适合长行 JSON/SVG
    """
    try:
        if offset < 0 or limit < 0:
            return tool_error("offset/limit 不能为负数", cause=ErrorCause.PARAM, retryable=False)
        if offset_unit not in {"line", "char"}:
            return tool_error("offset_unit 必须是 line 或 char", cause=ErrorCause.PARAM, retryable=False)
        fp = safe_path(file_path)
        if not os.path.isfile(fp):
            return path_error(file_path, fp, _ws_root(), sandbox=_SANDBOX, expected="file",
                              hint=notes_guard.memory_note_hint(file_path, fp))
        # Binary files: return metadata instead of trying to decode
        bin_exts = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".ico",
                    ".mp3", ".wav", ".ogg", ".flac", ".m4a", ".opus", ".amr",
                    ".mp4", ".avi", ".mkv", ".mov", ".webm",
                    ".zip", ".tar", ".gz", ".7z", ".rar",
                    ".doc", ".xls", ".ppt",
                    ".exe", ".dll", ".so", ".bin", ".dat", ".sqlite3"}
        ext = os.path.splitext(fp)[1].lower()
        if ext == ".ipynb":
            from entities.filesystem.notebook import summarize_notebook
            try:
                return summarize_notebook(fp)
            except Exception as e:
                return error_from_exception(e, action="读取 notebook")
        # 可解析文档（PDF/Word/Excel/PPT）：提取纯文本而非二进制存根
        if ext in (".pdf", ".docx", ".xlsx", ".pptx"):
            from entities._sdk import extract_document_text
            try:
                text = extract_document_text(fp)
            except Exception as e:
                return error_from_exception(e, action=f"解析文档 {os.path.basename(fp)}")
            return json.dumps({
                "type": "document",
                "path": fp,
                "ext": ext,
                "content": text,
                "lines": text.count("\n") + 1,
            }, ensure_ascii=False)
        if ext in bin_exts:
            size = os.path.getsize(fp)
            hint = ("旧版二进制格式（.doc/.xls/.ppt）无法直接解析，"
                    "可请用户另存为 .docx/.xlsx/.pptx 后再读"
                    if ext in (".doc", ".xls", ".ppt")
                    else "Use recognize_image for images, voice_to_text for audio")
            return json.dumps({
                "type": "binary",
                "path": fp,
                "size": size,
                "ext": ext,
                "hint": hint,
            }, ensure_ascii=False)

        previous = file_state.previous_read(fp)
        try:
            content, encoding, _ = read_text_with_metadata(
                fp, encoding, check_binary=True, previous=previous.content if previous else None,
            )
        except BinaryContent:
            return json.dumps({
                "type": "binary",
                "path": fp,
                "size": os.path.getsize(fp),
                "ext": ext,
                "hint": "Binary content detected. Use recognize_image for images, "
                        "voice_to_text for audio, or run_shell_command (e.g. `file`) "
                        "to inspect the file type.",
            }, ensure_ascii=False)

        if offset_unit == "char":
            return _read_character_window(fp, content, max(0, offset - 1), limit, encoding)
        start_line = max(1, offset) if offset > 0 else 1
        max_lines = min(limit, _READ_MAX_LINES) if limit > 0 else _READ_MAX_LINES

        total_lines = previous.lines if previous and previous.content is content else content.count("\n") + 1
        if start_line > total_lines:
            return tool_error(
                f"offset {start_line} 超出文件范围（共 {total_lines} 行）",
                cause=ErrorCause.PARAM, retryable=False, path=fp,
            )
        start_char = line_start(content, start_line, total_lines)
        body, selected = line_window(
            content, start_char, lines=min(max_lines, total_lines - start_line + 1),
            width=_READ_CHAR_WINDOW, chars=_READ_MAX_TOKENS * 4, max_bytes=_READ_MAX_BYTES,
        )
        if not selected:
            return _read_character_window(fp, content, start_char, 0, encoding)

        end_line = start_line + selected - 1
        numbered = _add_line_numbers(body, start_line)
        tail_notes: List[str] = []
        if end_line < total_lines:
            tail_notes.append(f"（第 {start_line}-{end_line} 行，共 {total_lines} 行；"
                              f"可用 offset={end_line + 1}{encoding_argument(encoding)} 继续读取）")
        if not content:
            tail_notes.append("（文件存在但内容为空）")

        output = numbered + ("\n" + " ".join(tail_notes) if tail_notes else "")
        end_char = min(len(content), start_char + len(body) + 1)
        return _read_receipt(fp, content, start_char, end_char, numbered, output, encoding, start_line=start_line)
    except UnicodeDecodeError:
        size = os.path.getsize(fp)
        return json.dumps({
            "type": "binary",
            "path": fp,
            "size": size,
            "hint": "Binary file, cannot read as text",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="读取文件",
                                    hint=notes_guard.memory_note_hint(file_path))


@tool(name="write_file", group="os", description=_WRITE_FILE_PROMPT)
@track_fs_op("file_path")
def write_file(file_path: str, content: str) -> str:
    """写入文件（覆盖）。目录不存在时自动创建。修改已有文件前必须先用 read_file 读取；
    对已有文件的局部修改请优先使用 edit_file（只发送差异部分）。

    Args:
        file_path: 文件路径（相对于 workspace）
        content: 要写入的文本内容
    """
    return _write_or_append(file_path, content, append=False)


# 编辑文件大小上限（1GiB）
_EDIT_MAX_FILE_BYTES = 1024 * 1024 * 1024


@tool(name="edit_file", group="os", tags=["always"], description=_EDIT_FILE_PROMPT)
@track_fs_op("file_path")
def edit_file(file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """在文件中执行精确的字符串替换。修改已有文件的首选方式（只发送差异，而非全文）。

    使用规则:
    - 修改文件前必须先用 read_file 完整读取当前内容，可分段累计。
    - old_string 必须精确匹配文件内容（保持 read_file 输出中行号前缀→之后的原始缩进）。
    - old_string 在文件中不唯一时会失败：请提供包含更多上下文的更大字符串，
      或设置 replace_all=True 替换所有出现处（适合重命名变量）。
    - 优先编辑已有文件，除非明确要求否则不要新建文件。

    Args:
        file_path: 文件路径（相对于 workspace 或绝对路径）
        old_string: 要被替换的原文（必须与 new_string 不同）
        new_string: 替换后的文本
        replace_all: 是否替换所有出现处，默认 False
    """
    # 容忍模型传入字符串形式的布尔值
    replace_all = coerce_bool_arg(replace_all, False)
    try:
        fp = safe_path(file_path)
    except Exception as e:
        return error_from_exception(e, action="解析文件路径",
                                    hint=notes_guard.memory_note_hint(file_path))

    try:
        with file_write_lock(Path(fp)):
            return _edit_locked(fp, file_path, old_string, new_string, replace_all)
    except Exception as exc:
        return error_from_exception(exc, action="编辑文件")


def _edit_locked(fp: str, file_path: str, old_string: str, new_string: str, replace_all: bool) -> str:
    """在同一路径写锁内完成创建或基于已展示正文的替换。"""
    def _err(message: str, code: int) -> str:
        return tool_error(message, code=code, path=fp)

    if old_string == new_string:
        return _err("未做任何修改：old_string 与 new_string 完全相同。", 1)

    if file_path.lower().endswith(".ipynb"):
        return _err("notebook 请使用 notebook_edit 按单元格编辑（直接字符串替换易损坏 JSON 结构）。", 5)

    exists = os.path.isfile(fp)
    if not exists:
        if old_string == "":
            # 空 old_string + 文件不存在 = 创建新文件
            guard = notes_guard.key_create_guard(file_path)
            if guard:
                return guard
            try:
                error = _save_document(fp, TextDocument(), new_string)
                if error:
                    return error
                return json.dumps({"ok": True, "path": fp,
                                   "message": f"文件创建成功: {fp}",
                                   "location": _location_of(fp)}, ensure_ascii=False)
            except Exception as e:
                return _err(f"创建文件失败: {e}", 11)
        suggestion = _suggest_similar_path(fp)
        return path_error(file_path, fp, _ws_root(), sandbox=_SANDBOX, expected="file",
                          code=4, detail=f"。{suggestion}" if suggestion else "",
                          hint=notes_guard.memory_note_hint(file_path, fp))

    if old_string == "":
        return _err("文件已存在，不能用空 old_string 创建。如需整体覆盖请使用 write_file，"
                    "局部修改请提供要替换的原文。", 3)

    try:
        if os.path.getsize(fp) > _EDIT_MAX_FILE_BYTES:
            return _err("文件超过 1GiB，无法编辑。", 10)
        document = _read_for_update(fp)
    except Exception as e:
        return _err(f"读取文件失败: {e}", 12)

    if isinstance(document, str):
        return document

    # new_string 逐行去尾空格（markdown 的尾空格是硬换行语法，跳过）
    if not file_path.lower().endswith((".md", ".mdx")):
        new_string = edit_utils.strip_trailing_whitespace(new_string)

    updated, occurrences = edit_utils.replace_matches(
        document.content, old_string, document.format_insert(new_string),
        raw=document.raw, replace_all=replace_all,
    )
    if not occurrences:
        preview = old_string[:200] + ("…" if len(old_string) > 200 else "")
        return _err(f"未在文件中找到要替换的字符串。请对照 read_file 的最新输出检查缩进与内容。\n"
                    f"old_string: {preview}", 8)

    if occurrences > 1 and not replace_all:
        return _err(
            f"找到 {occurrences} 处匹配，但 replace_all 为 False。"
            "请提供包含更多上下文的更大字符串以唯一定位，"
            "或设置 replace_all=True 替换所有出现处。", 9)

    if updated == document.raw:
        return _err("替换未产生任何变化，应用编辑失败。", 13)

    additions, removals = edit_utils.diff_stats(document.raw, updated)
    try:
        error = _save_document(fp, document, updated)
        if error:
            return error
    except Exception as e:
        return _err(f"写入文件失败: {e}", 14)

    replaced = occurrences if replace_all else 1
    result: Dict[str, Any] = {"ok": True, "path": fp,
                              "message": f"文件已更新（+{additions} -{removals} 行）。",
                              "location": _location_of(fp)}
    if replace_all:
        result["replaced"] = replaced
        result["message"] = f"已替换全部 {replaced} 处（+{additions} -{removals} 行）。"
    return json.dumps(result, ensure_ascii=False)


def _shell_write_check_enabled() -> bool:
    """shell 写操作预检开关（默认开）。"""
    try:
        from core.config import ConfigManager
        return bool(ConfigManager.get("sandbox_shell_write_check", True))
    except Exception:
        return True


def _suggest_similar_path(fp: str) -> str:
    """为不存在的路径给出相似文件建议（Did-you-mean）。"""
    parent = os.path.dirname(fp) or "."
    name = os.path.basename(fp)
    try:
        candidates = sorted(os.listdir(parent))[:200]
    except OSError:
        return ""
    import difflib
    close = difflib.get_close_matches(name, candidates, n=3, cutoff=0.5)
    if not close:
        return ""
    suggestions = ", ".join(os.path.join(parent, c) for c in close)
    return f"是否想编辑: {suggestions}？"


@tool(name="append_file", group="os")
@track_fs_op("path")
def append_file(path: str, content: str) -> str:
    """追加内容到文件末尾。

    Args:
        path: 文件路径
        content: 要追加的文本内容
    """
    return _write_or_append(path, content, append=True)


@tool(name="list_directory", group="os", tags=["always"], concurrency_safe=True,
      description=_LIST_DIRECTORY_PROMPT)
@track_fs_op("path")
def list_directory(path: str = ".", recursive: bool = False, max_depth: int = 3) -> str:
    """列出已知目录的内容，返回可直接用于文件工具的绝对路径。支持递归树形浏览。

    Args:
        path: 已知存在的目录（相对于工作区根或绝对路径），默认工作区根目录
        recursive: 是否递归列出子目录
        max_depth: 递归最大深度，默认 3
    """
    try:
        fp = safe_path(path)
        if not os.path.isdir(fp):
            return path_error(path, fp, _ws_root(), sandbox=_SANDBOX, expected="directory")

        if recursive:
            from entities.filesystem.scan import resolve_exclude_dirs
            excluded = resolve_exclude_dirs()
            tree, count, truncated = _build_tree(fp, max(0, max_depth), excluded)
            tree_payload: dict[str, Any] = {"path": fp, "tree": tree, "count": count, "truncated": truncated,
                                            "excluded_dirs": sorted(excluded)}
            if truncated:
                tree_payload["hint"] = "目录树未全部展开；请缩小 path 或用 search_files 按名称搜索。"
            return json.dumps(tree_payload, ensure_ascii=False)

        items: List[Dict[str, Any]] = []
        for name in sorted(os.listdir(fp)):
            full = os.path.join(fp, name)
            entry: Dict[str, Any] = {"name": name, "path": full}
            if os.path.isdir(full):
                entry["type"] = "dir"
            else:
                entry["type"] = "file"
                try:
                    entry["size"] = os.path.getsize(full)
                except OSError:
                    log("list_directory 异常已忽略", "DEBUG")
            items.append(entry)
        payload: Dict[str, Any] = {
            "path": fp, "count": len(items), "items": items[:200], "truncated": len(items) > 200,
        }
        if payload["truncated"]:
            payload["hint"] = "仅返回前 200 项；用 search_files 在该目录按名称或内容缩小范围。"
        return json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出目录")


def _build_tree(dir_path: str, max_depth: int, excluded: frozenset[str]) -> tuple[list[dict[str, Any]], int, bool]:
    """使用整棵树共享的项数预算，不跟随目录符号链接或展开噪声目录。"""
    remaining = 200
    truncated = False

    def walk(path: str, depth: int) -> list[dict[str, Any]]:
        nonlocal remaining, truncated
        items: list[dict[str, Any]] = []
        try:
            for name in sorted(os.listdir(path)):
                if not remaining:
                    truncated = True
                    break
                remaining -= 1
                full = os.path.join(path, name)
                entry: dict[str, Any] = {"name": name, "path": full}
                if os.path.isdir(full):
                    entry["type"] = "dir"
                    entry["children"] = (
                        walk(full, depth + 1)
                        if depth < max_depth and name not in excluded and not os.path.islink(full) else "..."
                    )
                else:
                    entry["type"] = "file"
                    try:
                        entry["size"] = os.path.getsize(full)
                    except OSError:
                        log("目录项信息读取失败", "DEBUG")
                items.append(entry)
        except OSError as exc:
            truncated = True
            log(f"目录树读取不完整: {exc}", "DEBUG")
        return items

    tree = walk(dir_path, 0)
    return tree, 200 - remaining, truncated


@tool(name="file_info", group="os", concurrency_safe=True)
@track_fs_op("path")
def file_info(path: str) -> str:
    """获取文件或目录的详细信息（存在性、类型、大小、修改时间）。

    Args:
        path: 文件或目录路径
    """
    try:
        fp = safe_path(path)
        e = os.path.exists(fp)
        info: Dict[str, Any] = {"path": path, "resolved": fp, "exists": e}
        if e:
            info["is_file"] = os.path.isfile(fp)
            info["is_dir"] = os.path.isdir(fp)
            try:
                stat = os.stat(fp)
                info["size"] = stat.st_size
                info["modified"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))
            except OSError:
                log("file_info 异常已忽略", "DEBUG")
        return json.dumps(info, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取文件信息")


@tool(name="copy_file", group="os")
@track_fs_op("src", "dst")
def copy_file(src: str, dst: str) -> str:
    """复制文件。

    Args:
        src: 源文件路径
        dst: 目标文件路径
    """
    try:
        import shutil
        src_fp = safe_path(src)
        dst_fp = safe_path(dst)
        if not os.path.isfile(src_fp):
            return tool_error(f"源文件不存在: {src}", cause=ErrorCause.NOT_FOUND,
                              retryable=False)
        os.makedirs(os.path.dirname(dst_fp) or ".", exist_ok=True)
        target = os.path.join(dst_fp, os.path.basename(src_fp)) if os.path.isdir(dst_fp) else dst_fp
        before = capture_file(target)
        copied_path = shutil.copy2(src_fp, dst_fp)
        emit_file_change(copied_path, before, capture_file(copied_path))
        return json.dumps({"ok": True, "src": src_fp, "dst": dst_fp,
                           "location": _location_of(dst_fp)}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="复制文件")


@tool(name="move_file", group="os")
@track_fs_op("src", "dst")
def move_file(src: str, dst: str) -> str:
    """移动或重命名文件。

    Args:
        src: 源文件路径
        dst: 目标文件路径
    """
    try:
        import shutil
        src_fp = safe_path(src)
        dst_fp = safe_path(dst)
        if not os.path.exists(src_fp):
            return tool_error(f"源路径不存在: {src}", cause=ErrorCause.NOT_FOUND,
                              retryable=False)
        os.makedirs(os.path.dirname(dst_fp) or ".", exist_ok=True)
        before = capture_file(src_fp)
        moved_path = shutil.move(src_fp, dst_fp)
        emit_file_change(moved_path, before, capture_file(moved_path), move_from=src_fp)
        return json.dumps({"ok": True, "src": src_fp, "dst": dst_fp,
                           "location": _location_of(dst_fp)}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="移动文件")


@tool(name="delete_file", group="os")
@track_fs_op("path")
def delete_file(path: str) -> str:
    """删除文件（不删除目录）。

    Args:
        path: 要删除的文件路径
    """
    try:
        fp = safe_path(path)
        if not os.path.isfile(fp):
            return tool_error(f"文件不存在或不是文件: {path}",
                              cause=ErrorCause.NOT_FOUND, retryable=False)
        before = capture_file(fp)
        os.remove(fp)
        emit_file_change(fp, before, FileSnapshot(exists=False))
        return json.dumps({"ok": True, "deleted": fp,
                           "location": _location_of(fp)}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="删除文件")


@tool(name="mkdir", group="os")
@track_fs_op("path")
def mkdir(path: str) -> str:
    """创建目录（递归创建父目录）。

    Args:
        path: 目录路径
    """
    try:
        fp = safe_path(path)
        os.makedirs(fp, exist_ok=True)
        return json.dumps({"ok": True, "path": fp,
                           "location": _location_of(fp)}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="创建目录")


@tool(name="search_files", group="os", tags=["always"], concurrency_safe=True,
      description=_SEARCH_FILES_PROMPT)
@track_fs_op("path")
def search_files(path: str = ".", pattern: str = "*", content_pattern: str = "",
                 max_results: int = 50) -> str:
    """按名称或内容搜索已知文件或目录；结果返回可直接使用的绝对路径。

    Args:
        path: 搜索目录或单个文件（相对于工作区根或绝对路径）
        pattern: 文件/目录名 glob，如 'graph'、'*.png'（任意深度）；含 / 时匹配相对路径
        content_pattern: 文件内容正则，提供时返回匹配文件及命中行
        max_results: 最大返回数量，默认 50，范围 1~200
    """
    try:
        fp = safe_path(path)
        if not (os.path.isdir(fp) or os.path.isfile(fp)):
            return path_error(path, fp, _ws_root(), sandbox=_SANDBOX, expected="path")

        max_results = min(200, max(1, max_results))

        from entities.filesystem.scan import (
            ScanBudget,
            content_search,
            iter_matches,
            resolve_exclude_dirs,
        )
        exclude = resolve_exclude_dirs()
        budget = ScanBudget()

        if not content_pattern:
            # 按修改时间倒序（最近修改在前）；
            # 目录沉底——mtime 排序对目录无操作价值。path 保持绝对路径
            # （可直接传给 read_file 等工具）
            from heapq import nsmallest

            entries = nsmallest(
                max_results + 1, iter_matches(fp, pattern, exclude, budget=budget),
                key=lambda e: (not e.is_dir, -e.mtime),
            )
            matches = [
                {"path": os.path.normpath(e.abspath), "name": os.path.basename(e.abspath),
                 "type": "dir" if e.is_dir else "file", "size": e.size}
                for e in entries[:max_results]
            ]
            return json.dumps({
                "pattern": pattern,
                "root": fp,
                "excluded_dirs": sorted(exclude),
                "count": len(matches),
                "truncated": len(entries) > max_results or budget.timed_out,
                "timed_out": budget.timed_out,
                "results": matches,
            }, ensure_ascii=False)

        # 内容搜索模式（grep 语义）
        import re
        try:
            regex = re.compile(content_pattern)
        except re.error as e:
            return tool_error(f"无效的正则表达式: {e}", cause=ErrorCause.PARAM,
                              retryable=False)

        scan = content_search(fp, pattern, regex, exclude, max_results=max_results, budget=budget)
        return json.dumps({
            "pattern": pattern,
            "content_pattern": content_pattern,
            "root": fp,
            "excluded_dirs": sorted(exclude),
            "count": len(scan.hits),
            "truncated": scan.truncated,
            "timed_out": budget.timed_out,
            "coverage": scan.coverage(),
            "results": [
                {"path": os.path.normpath(h.abspath), "matches": h.lines, "truncated": h.truncated}
                for h in scan.hits
            ],
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="搜索文件")


# ------------------------------------------------------------------
# Shell / Python 执行
# ------------------------------------------------------------------


def _redundant_workspace_prefix(command: str, cwd: str = "") -> Optional[str]:
    """返回命令中误带 workspace 目录名前缀的相对路径 token。

    cwd 已是 workspace 根目录，该前缀会指向不存在的嵌套路径（workspace/workspace/...）。
    仅用于失败归因提示，不做拦截；无命中返回 None。
    """
    root = _ws_root()
    cwd = cwd or root
    if os.path.normcase(os.path.abspath(cwd)) != os.path.normcase(os.path.abspath(root)):
        return None
    prefix = os.path.basename(root) + "/"
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    for token in tokens:
        if token.startswith(prefix) and not os.path.exists(os.path.join(cwd, token)):
            return token
    return None


# Python 缺失模块错误（No module named xxx / ModuleNotFoundError: No module named 'xxx'）
_MISSING_MODULE_RE = re.compile(r"No module named '?([\w.]+)'?")


def _missing_module_hint(stdout: str, stderr: str) -> Optional[str]:
    """提示 PATH 中的 uv 环境，不从其他模块导入失败推断 pip 状态。"""
    match = _MISSING_MODULE_RE.search(stderr) or _MISSING_MODULE_RE.search(stdout)
    if not match:
        return None
    shell = shell_python()
    if not shell or not detect_env_manager(shell[1])["uv_managed"]:
        return None
    missing = "，本次运行报告不含 pip" if match.group(1) == "pip" else ""
    return f"PATH 中的 {shell[0]} 位于 uv 创建的虚拟环境{missing}"


def _shell_violation(command: str, ws_root: str, cwd: str) -> str:
    """一次性命令、后台任务和交互输入使用同一份工作区及便签检查。"""
    # 沙箱预检：拦截漂出 workspace 的写操作（配置 sandbox_shell_write_check 可关）
    if _SANDBOX and _shell_write_check_enabled():
        from entities.filesystem.shell_guard import check_command_safety
        violation = check_command_safety(command, ws_root)
        if violation:
            return tool_error(
                f"沙箱拦截: {violation}。"
                "沙箱开启时不允许向 workspace 外写入。"
                "请改用 workspace 内路径，或由管理员关闭沙箱/该检查。",
                cause=ErrorCause.PERMISSION, retryable=False,
                sandbox_violation=True,
            )

    if notes_guard.in_notes_root(os.path.realpath(cwd)):
        return notes_guard.shell_violation_error(notes_guard.ShellViolation(cwd, "notes_path"))

    # 便签键空间守卫：键误用（注定 ENOENT）与便签树直接路径访问在执行前拦截，
    # 返回 notes 工具路由指引，不消耗一次执行（前台/后台同纪律）
    notes_violation = notes_guard.find_shell_violation(command, cwd)
    if notes_violation:
        return notes_guard.shell_violation_error(notes_violation)
    return ""


async def authorize_terminal(target: Target, command: str | None) -> str:
    """打开和提交每一行时重新核验当前目录与命令权限。"""
    from .paths import check_sandbox

    _load_config()
    root = _ws_root()
    if _SANDBOX and not check_sandbox(target.cwd, root):
        return tool_error("交互终端已离开工作区，请关闭并重新打开", cause=ErrorCause.PERMISSION, retryable=False)
    line = target.name if command is None else command
    if violation := _shell_violation(line, root, target.cwd):
        return violation
    return await command_permission("run_shell_command", line, shell=target.name, work_dir=target.cwd)


@tool(name="shell_terminal", group="os", timeout=60)
async def shell_terminal(action: Action, terminal_id: str = "", command: str = "", shell: str = "",
                         work_dir: str = "", wait_ms: int = 500, max_chars: int = 4000) -> str:
    """按需打开持续的本机终端。仅需单次命令或后台日志时用 run_shell_command。

    同一终端保留目录、环境和交互程序。一次发送一行，输入送达不保证执行完成。
    先读取提示和状态再决定下一步，不要输入凭据。任务结束后 close 释放。

    Args:
        action: open 打开，send 输入，read 读取新增输出，interrupt 发送 Ctrl+C，close 关闭，list 列出
        terminal_id: 除 open/list 外必填，使用本会话返回的终端标识
        command: open 可带首行，send 自动回车，空串只按回车
        shell: 仅 open 指定本机可用解释器
        work_dir: 仅 open 指定工作区内起点，不改变一次性命令目录
        wait_ms: 最多等待新输出的毫秒数，0~10000
        max_chars: 本次最多取回的字符数，1~16000
    """
    from core.shell_env import resolve_shell

    from .shell_state import get_cwd

    try:
        target = None
        if action == "open":
            _load_config()
            root = _ws_root()
            os.makedirs(root, exist_ok=True)
            cwd = safe_path(work_dir) if work_dir else get_cwd(root, sandbox=_SANDBOX)
            if not os.path.isdir(cwd):
                return tool_error("终端工作目录不存在", cause=ErrorCause.NOT_FOUND, outcome="not_started")
            target = Target(resolve_shell(shell, interactive=True).name, cwd)
        elif shell or work_dir:
            return tool_error("只能在打开终端时指定解释器和工作目录", cause=ErrorCause.PARAM)
        return await terminal_tool("shell_terminal", action, terminal_id, command, wait_ms, max_chars, target)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM)
    except Exception as exc:
        return error_from_exception(exc, action="打开本机终端")


@tool(name="run_shell_command", group="os", tags=["always"], description=_SHELL_PROMPT,
      timeout=_FOREGROUND_TIMEOUT + 15)
@track_fs_op("command")
def run_shell_command(command: str, timeout: int = 0, run_in_background: bool = False,
                      shell: str = "", work_dir: str = "", expected_exit_codes: list[int] | None = None) -> str:
    """在系统 shell 中执行命令并返回输出结果。

    前台命令在独立进程中执行并捕获工作目录，Windows 仅成功时更新。
    后台命令的 cd 只影响本次进程。沙箱开启时目录漂出 workspace 自动重置。
    stdout 超过 30000 字符、stderr 超过 2000 字符时分别落盘，返回首尾预览和文件路径。

    工具偏好：搜文件用 search_files（而非 find/ls）、读文件用 read_file（而非 cat/head）、
    编辑文件用 edit_file（而非 sed/awk）、写文件用 write_file（而非 echo >/cat <<EOF）。

    Args:
        command: 要执行的 shell 命令字符串
        timeout: 秒数，0 用默认值。前台到时失败，后台到时只提醒
        run_in_background: true 立即返回任务 ID 和输出文件路径，可用 read_file 看进度，完成后自动通知
        shell: 本机解释器名称；缺省使用系统命令解释器
        work_dir: 仅本次使用的起点，相对 workspace 或绝对路径
        expected_exit_codes: 查询命令明确允许的额外退出码（0 到 255 的整数数组，默认仅 0），保留实际值
    """
    # 容忍模型传入字符串形式的布尔值
    run_in_background = coerce_bool_arg(run_in_background, False)
    try:
        from core.shell_env import resolve_shell
        from entities.filesystem import shell_state
        from entities.filesystem.foreground import run_foreground

        if not command.strip():
            return argument_error("命令不能为空")
        try:
            expected = expected_codes(expected_exit_codes)
        except ValueError as exc:
            return argument_error(str(exc))
        _load_config()
        ws_root = _ws_root()
        interpreter = resolve_shell(shell)

        os.makedirs(ws_root, exist_ok=True)
        initial = shell_state.get_cwd(ws_root, sandbox=_SANDBOX)
        cwd = safe_path(work_dir) if work_dir else initial
        if not os.path.isdir(cwd):
            return tool_error("命令工作目录不存在", cause=ErrorCause.NOT_FOUND, cwd=cwd, outcome="not_started")
        if violation := _shell_violation(command, ws_root, cwd):
            return violation

        if run_in_background:
            # 0 = 自动：后台缺省预期时长由 launch_background 读
            # background_shell_alert_after 决定（超时提醒语义，不终止进程）
            background_result = launch_background(
                command, cwd, ws_root, interpreter=interpreter, expected=expected,
                timeout_sec=float(timeout) if timeout > 0 else 0.0,
            )
            background_result.update(cwd=cwd, shell_cwd=initial, workspace_root=ws_root, shell=interpreter.name)
            return json.dumps(background_result, ensure_ascii=False)

        timeout = _FOREGROUND_TIMEOUT if timeout <= 0 else min(max(1, int(timeout)), 86400)

        run_cmd, pwd_file = ((command, "") if work_dir else
                             shell_state.wrap_command_capture_pwd(command, interpreter.name))
        cursor = shell_state.begin_command() if pwd_file else None
        try:
            result, output = run_foreground(interpreter.command(run_cmd), timeout=timeout, cwd=cwd, workspace=ws_root)
        finally:
            captured = shell_state.read_captured_pwd(pwd_file, interpreter.name) if pwd_file else None
        notes: List[str] = []
        if captured and result.returncode is not None and shell_state.set_cwd(
                captured, ws_root, sandbox=_SANDBOX, cursor=cursor):
            notes.append("注意: 工作目录已重置回 workspace 根目录（沙箱不允许漂出）")

        payload: Dict[str, Any] = {
            **output,
            "cwd": cwd, "shell": interpreter.name,
            "shell_cwd": shell_state.get_cwd(ws_root, sandbox=_SANDBOX),
            "workspace_root": ws_root,
        }
        if result.cancelled:
            return tool_error("命令已停止，先核对已有输出及产物", cause=ErrorCause.USER_CANCEL,
                              retryable=False, cancelled=True, outcome="unknown", ok=False, **payload)
        if result.timed_out:
            return tool_error(
                f"命令超过 {timeout} 秒，输出可能不完整", cause=ErrorCause.TIMEOUT, retryable=False,
                outcome="unknown", timed_out=True, timeout_seconds=timeout, ok=False, **payload,
                hint="先核对部分输出和已发生的操作，勿直接重跑。耗时工作可用 run_in_background=true，按返回的任务 ID 查看进度。",
            )
        if result.returncode is None:
            return tool_error(output["stderr"] or "未收到进程退出状态", cause=ErrorCause.INTERNAL,
                              outcome="unknown", retryable=False, ok=False, **payload)
        payload["returncode"] = result.returncode
        payload = exit_receipt(payload, result.returncode, expected)
        # 失败反馈保留退出码语义，并针对已知路径错误提供恢复指引。
        if not payload["ok"]:
            # 非零码 + 无错误输出的语义提示（grep 无匹配/条件不成立 vs 真实错误，
            # 避免模型把否定结果当故障盲目重试或谎报失败）
            if not output["stderr"]:
                notes.append(
                    "注意: 非零退出码且无 stderr 不足以判定原因；grep 的 1 可表示无匹配，"
                    "其他程序也可能仅在 stdout 报错。请结合命令语义和输出判断；"
                    "文件搜索优先 search_files，零匹配会返回正常查询结果。"
                )
            path_hint = shell_path_hint(output["stderr"])
            if path_hint:
                payload["hint"] = path_hint
            redundant = _redundant_workspace_prefix(command, cwd)
            if redundant:
                prefix = os.path.basename(_ws_root()) + "/"
                stripped = redundant
                while stripped.startswith(prefix):
                    stripped = stripped[len(prefix):]
                notes.append(
                    f"注意: 工作目录已是 workspace 根目录，{redundant} 的 {prefix} 前缀多余"
                    f"（指向不存在的嵌套路径），直接写 {stripped.rstrip('/') or '.'} 即可"
                )
            # 便签索引键形态但两处都不存在：附键空间事实归因（cwd 下存在则失败另有
            # 原因；便签树内存在的键已在执行前被 notes_guard 拦截，不会到这里）
            key = notes_guard.find_key_token(command)
            if key and not os.path.exists(os.path.join(str(payload["cwd"]), key)):
                notes.append(notes_guard.key_space_note(key))
            module_hint = _missing_module_hint(output["stdout"], output["stderr"])
            if module_hint:
                notes.append(module_hint)
        if notes:
            payload["notes"] = notes
        return json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="执行 shell 命令")


@tool(name="python_exec", group="os")
@track_fs_op()
def python_exec(code: str, timeout: int = 30) -> str:
    """执行 Python 代码片段并返回输出结果，适合数据计算、文本处理等场景。

    注意：本工具直接启动 Python 进程，不经过 run_shell_command 的 shell 写预检；
    子进程工作目录无条件锚定 workspace 根（相对路径基准与文件工具一致）。

    Args:
        code: 要执行的 Python 代码
        timeout: 超时时间（秒），默认 30
    """
    import sys

    from entities.filesystem.foreground import run_foreground
    try:
        _load_config()
        timeout = max(1, int(timeout))
        # cwd 无条件锚定 workspace：曾仅在沙箱开启时设定，关闭时子进程以
        # 项目根为 cwd，AI 代码中的相对路径会误写项目根
        ws_abs = _ws_root()
        os.makedirs(ws_abs, exist_ok=True)
        result, output = run_foreground([sys.executable, "-u", "-X", "utf8", "-c", code], timeout=timeout,
                                        cwd=ws_abs, workspace=ws_abs, stderr_limit=1000)
        if result.cancelled or result.timed_out:
            return tool_error("Python 执行已停止" if result.cancelled else f"Python 执行超时 ({timeout}s)",
                              cause=ErrorCause.USER_CANCEL if result.cancelled else ErrorCause.TIMEOUT,
                              retryable=False, outcome="unknown", ok=False, timed_out=result.timed_out, **output,
                              hint="先核对已有输出、文件或目标状态，再决定续做范围。")
        if result.returncode is None:
            return tool_error(output["stderr"] or "未收到 Python 进程退出状态", cause=ErrorCause.INTERNAL,
                              outcome="unknown", retryable=False, ok=False, **output)
        payload: dict[str, Any] = {**output, "returncode": result.returncode}
        payload = exit_receipt(payload, result.returncode)
        return json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="执行 Python 代码")

# 挂载同实体的 notebook 工具（discover_entities 只导入 tools.py）
from core.log import log
from entities.filesystem import notebook as _notebook  # noqa: F401,E402
