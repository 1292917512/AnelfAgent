"""工作区文件服务 — 目录树 / 读写 / 移动 / 上传 / 搜索的业务逻辑。

沙箱规则：workspace 根走 entities.filesystem 的沙箱解析（与 AI 文件工具同基准），
project 根限制在项目目录内（符号链接解析后校验）。错误经 WorkspaceError 携带
HTTP 语义（status_code），由路由层统一映射为响应。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Protocol

from core.file_utils import atomic_write_bytes, file_write_lock
from core.log import log
from core.path import project_root
from services.workspace_files import MAX_READ_BYTES, SKIP_DIRS, DirectoryTree, is_binary, search_files


class UploadStream(Protocol):
    """上传流接口（与框架无关，fastapi.UploadFile 天然满足）。"""

    async def read(self, n: int = -1) -> bytes: ...
    async def close(self) -> None: ...

_MAX_WRITE_BYTES = 2 * 1024 * 1024
_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
_TREE_MAX_ENTRIES = 500
_PROJECT_TREE_MAX_ENTRIES = 3000
# 单层目录返回上限：顶层（请求目标本身）不受全局配额限制，只受本上限约束，
# 保证任何目录都能被逐层展开到
_DIR_MAX_CHILDREN = 500
_SEARCH_MAX_RESULTS = 30


class WorkspaceError(Exception):
    """工作区操作错误（status_code/detail 由路由层映射为 HTTP 响应）。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class WorkspaceService:
    """工作区文件操作（Web 侧入口，全部方法线程安全：同步 I/O 由调用方 to_thread）。"""

    # ------------------------------------------------------------------
    # 路径解析
    # ------------------------------------------------------------------

    @staticmethod
    def workspace_root() -> str:
        """返回工作区根目录绝对路径（统一解析入口，与 AI 文件工具同基准）。"""
        from services.filesystem import workspace_root
        root_abs = workspace_root()
        os.makedirs(root_abs, exist_ok=True)
        return root_abs

    def resolve_root(self, root: str) -> str:
        """按 root 参数解析基准目录，仅支持 workspace / project。"""
        if root == "project":
            return project_root()
        return self.workspace_root()

    def resolve(self, path: str, root: str) -> str:
        """按 root 统一解析路径：workspace 走工作区沙箱，project 限制在项目根内。"""
        if root == "project":
            return self._safe_project_path(path)
        if not path:
            return self.workspace_root()
        from services.filesystem import safe_workspace_path
        try:
            # 文件树返回的相对路径逐段有效，先锚定再做沙箱检查，避免工具层剥掉与根同名的首段。
            return safe_workspace_path(os.path.join(self.workspace_root(), path))
        except ValueError as e:
            raise WorkspaceError(403, str(e)) from e

    @staticmethod
    def _safe_project_path(path: str) -> str:
        """项目根沙箱路径解析（限制在项目根内，符号链接解析后校验）。"""
        root = os.path.realpath(project_root())
        abs_path = os.path.realpath(os.path.join(root, path)) if path else root
        if abs_path != root and not abs_path.startswith(root + os.sep):
            raise WorkspaceError(403, "路径超出项目根目录")
        return abs_path

    def rel(self, path: str, *, root: str = "") -> str:
        """绝对路径转相对路径（posix 风格）。"""
        base = root or self.workspace_root()
        return os.path.relpath(path, base).replace(os.sep, "/")

    # ------------------------------------------------------------------
    # 目录树
    # ------------------------------------------------------------------

    def get_tree(self, path: str, depth: int, root: str) -> Dict[str, Any]:
        """获取目录树（请求目标的直接子级不受全局配额限制，仅受单层上限）。"""
        base_root = self.resolve_root(root)
        base = self.resolve(path, root)
        if not os.path.isdir(base):
            raise WorkspaceError(404, "目录不存在")
        budget = _PROJECT_TREE_MAX_ENTRIES if root == "project" else _TREE_MAX_ENTRIES
        tree = DirectoryTree(budget, _DIR_MAX_CHILDREN)
        relative = "" if base == base_root else self.rel(base, root=base_root)
        children = tree.read(base, relative, depth)
        return {"path": relative, "children": children, "truncated": tree.truncated}

    # ------------------------------------------------------------------
    # 文件读写
    # ------------------------------------------------------------------

    def read_file(self, path: str, root: str) -> Dict[str, Any]:
        """读取文本文件内容（上限 512KB，二进制文件只返回元信息）。"""
        fp = self.resolve(path, root)
        if not os.path.isfile(fp):
            raise WorkspaceError(404, "文件不存在")
        size = os.path.getsize(fp)
        result: Dict[str, Any] = {
            "path": self.rel(fp, root=self.resolve_root(root)),
            "name": os.path.basename(fp),
            "size": size,
            "modified": int(os.path.getmtime(fp)),
            "binary": is_binary(fp),
            "truncated": False,
            "content": "",
            "version": "",
        }
        if result["binary"] or size > MAX_READ_BYTES:
            if not result["binary"]:
                result["truncated"] = True
            return result
        try:
            raw = Path(fp).read_bytes()
            result["version"] = hashlib.sha256(raw).hexdigest()
            result["content"] = raw.decode("utf-8-sig").replace("\r\n", "\n")
        except UnicodeDecodeError:
            result["binary"] = True
        except OSError as e:
            raise WorkspaceError(500, f"读取文件失败: {e}") from e
        return result

    def resolve_existing_file(self, path: str, root: str) -> str:
        """解析并校验一个存在的文件（原始字节服务用），返回绝对路径。"""
        fp = self.resolve(path, root)
        if not os.path.isfile(fp):
            raise WorkspaceError(404, "文件不存在")
        return fp

    def write_file(self, path: str, content: str, root: str, expected_version: str | None) -> Dict[str, Any]:
        """校验读取版本后原子保存 UTF-8 文本；空版本仅允许新建。"""
        if len(content.encode("utf-8")) > _MAX_WRITE_BYTES:
            raise WorkspaceError(413, "文件内容超过 2MB 限制")
        fp = self.resolve(path, root)
        if os.path.isdir(fp):
            raise WorkspaceError(400, "目标是目录")
        try:
            target = Path(fp)
            with file_write_lock(target):
                if target.exists() and target.stat().st_size > _MAX_WRITE_BYTES:
                    raise WorkspaceError(409, "磁盘文件已超出可编辑大小，请重新打开检查")
                raw = target.read_bytes() if target.exists() else None
                version = hashlib.sha256(raw).hexdigest() if raw is not None else None
                if version != expected_version:
                    raise WorkspaceError(409, "文件已被其他操作修改，请比较最新版本后再保存")
                if raw is not None:
                    try:
                        raw.decode("utf-8-sig")
                    except UnicodeDecodeError as exc:
                        raise WorkspaceError(415, "文件不是可编辑的 UTF-8 文本") from exc
                text = content.replace("\r\n", "\n")
                if raw and b"\r\n" in raw:
                    text = text.replace("\n", "\r\n")
                data = (b"\xef\xbb\xbf" if raw and raw.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")
                atomic_write_bytes(target, data)
                result = {
                    "path": self.rel(fp, root=self.resolve_root(root)), "name": target.name,
                    "size": len(data), "modified": target.stat().st_mtime,
                    "binary": False, "truncated": len(data) > MAX_READ_BYTES,
                    "content": content.replace("\r\n", "\n"),
                    "version": hashlib.sha256(data).hexdigest(),
                }
        except OSError as e:
            raise WorkspaceError(500, f"写入文件失败: {e}") from e
        rel = self.rel(fp, root=self.resolve_root(root))
        log(f"工作台写入文件: {rel}", "DEBUG", tag="工作区")
        return result

    def make_dir(self, path: str, root: str) -> Dict[str, Any]:
        """创建目录（已存在则幂等）。"""
        fp = self.resolve(path, root)
        try:
            os.makedirs(fp, exist_ok=True)
        except OSError as e:
            raise WorkspaceError(500, f"创建目录失败: {e}") from e
        return {"status": "ok", "path": self.rel(fp, root=self.resolve_root(root))}

    def move_entry(self, src: str, dst: str, root: str) -> Dict[str, Any]:
        """重命名 / 移动文件或目录（dst 为目标全路径，目标父目录须已存在）。"""
        base_root = self.resolve_root(root)
        src_abs = self.resolve(src, root)
        dst_abs = self.resolve(dst, root)
        if not os.path.exists(src_abs):
            raise WorkspaceError(404, "源路径不存在")
        if src_abs == dst_abs:
            return {"status": "ok", "path": self.rel(src_abs, root=base_root)}
        if dst_abs == base_root:
            raise WorkspaceError(400, "不能覆盖根目录")
        if os.path.exists(dst_abs):
            raise WorkspaceError(409, "目标路径已存在")
        if os.path.isdir(src_abs):
            src_real = os.path.realpath(src_abs)
            dst_real = os.path.realpath(dst_abs)
            if dst_real == src_real or dst_real.startswith(src_real + os.sep):
                raise WorkspaceError(400, "不能把目录移动到自身内部")
        if not os.path.isdir(os.path.dirname(dst_abs)):
            raise WorkspaceError(404, "目标目录不存在")
        try:
            shutil.move(src_abs, dst_abs)
        except OSError as e:
            raise WorkspaceError(500, f"移动失败: {e}") from e
        rel = self.rel(dst_abs, root=base_root)
        log(f"工作台移动: {self.rel(src_abs, root=base_root)} -> {rel}", "DEBUG", tag="工作区")
        return {"status": "ok", "path": rel}

    def delete_entry(self, path: str, root: str) -> None:
        """删除文件或目录（目录递归删除）。"""
        fp = self.resolve(path, root)
        if os.path.normcase(os.path.realpath(fp)) == os.path.normcase(os.path.realpath(self.resolve_root(root))):
            raise WorkspaceError(400, "不能删除根目录")
        if not os.path.exists(fp):
            raise WorkspaceError(404, "路径不存在")
        try:
            if os.path.isdir(fp):
                shutil.rmtree(fp)
            else:
                os.remove(fp)
        except OSError as e:
            raise WorkspaceError(500, f"删除失败: {e}") from e
        log(f"工作台删除: {self.rel(fp, root=self.resolve_root(root))}", "DEBUG", tag="工作区")

    def upload_target_dir(self, dir_path: str, root: str, filename: str) -> str:
        """校验上传目标目录与文件名，返回落盘绝对路径（重名拒绝覆盖）。"""
        target_dir = self.resolve(dir_path, root)
        if not os.path.isdir(target_dir):
            raise WorkspaceError(404, "目标目录不存在")
        name = os.path.basename(filename or "").strip()
        if not name or name.startswith(".") or name in SKIP_DIRS:
            raise WorkspaceError(400, "非法文件名")
        fp = os.path.join(target_dir, name)
        if os.path.exists(fp):
            raise WorkspaceError(409, "同名文件已存在")
        return fp

    async def save_upload(self, file: UploadStream, fp: str, root: str) -> Dict[str, Any]:
        """独占创建上传文件，分块写入，失败时清理未完成内容。"""
        total = 0
        created = False
        try:
            with open(fp, "xb") as out:
                created = True
                while chunk := await file.read(1024 * 1024):
                    total += len(chunk)
                    if total > _MAX_UPLOAD_BYTES:
                        raise WorkspaceError(413, "文件超过 50MB 上传限制")
                    write = asyncio.create_task(asyncio.to_thread(out.write, chunk))
                    try:
                        await asyncio.shield(write)
                    except asyncio.CancelledError:
                        await write
                        raise
        except BaseException as exc:
            if created:
                try:
                    os.remove(fp)
                except OSError:
                    log("未完成上传清理失败", "WARNING", tag="工作区")
            if isinstance(exc, FileExistsError):
                raise WorkspaceError(409, "同名文件已存在") from exc
            raise
        finally:
            await file.close()
        rel = self.rel(fp, root=self.resolve_root(root))
        log(f"工作台上传: {rel} ({total}B)", "DEBUG", tag="工作区")
        return {"status": "ok", "path": rel, "size": total}

    # ------------------------------------------------------------------
    # 搜索
    # ------------------------------------------------------------------

    def search_files(self, q: str, limit: int = _SEARCH_MAX_RESULTS, root: str = "workspace") -> Dict[str, Any]:
        """在指定根内执行文件名 + 内容搜索（同步实现，调用方负责 to_thread）。"""
        return {"query": q, "files": search_files(self.resolve_root(root), q, limit)}
