"""Move a stopped checkout transactionally, preserving user files and Git state.

The desktop requests shutdown separately, after user confirmation. This worker never
kills a service. A durable journal recovers interrupted commits before reconnecting.
"""

from __future__ import annotations

import configparser
import errno
import json
import os
import shutil
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Callable

from app.manager import pid_alive
from app.migration_config import relocate_project_config
from app.migration_copy import CopyCheckpoint
from app.migration_links import Link, create_link, environment_links, plan_link, restore_links
from app.migration_windows import check_move_access
from app.windows_junction import is_junction
from core.host_protocol import HostLock, write_json

Report = Callable[[str, int, int], None]
_LOCK_FILES = {"logs/project-operation.lock", "logs/manager/manager.lock", "logs/anelf.pid.lock"}


def validate_project(root: Path, *, moving: bool = False) -> Path:
    """Accept existing checkouts; linked Git worktrees may be used only in place."""
    root = root.absolute()
    if not all((root / name).is_file() for name in ("pyproject.toml", "uv.lock", "launch.py")):
        raise ValueError("请选择包含 pyproject.toml、uv.lock 和 launch.py 的 AnelfAgent 项目目录。")
    if not (root / ".git").exists():
        raise ValueError("所选目录不是 Git 项目。")
    if moving:
        if root.is_symlink() or is_junction(root) or not (root / ".git").is_dir():
            raise ValueError("链接目录或 Git worktree 请取消迁移勾选，直接使用原目录。")
        _validate_git_directory(root / ".git", root)
    return root.resolve()


def _validate_git_directory(directory: Path, root: Path) -> None:
    for name in ("worktrees", "objects/info/alternates"):
        item = directory / name
        if item.exists() and (any(item.iterdir()) if item.is_dir() else item.stat().st_size):
            raise ValueError(f"Git 关联尚不能独立迁移：{item.relative_to(root)}。请保留原目录使用；更换下载源不会修复此结构。")


def validate_git_link(item: Path, root: Path) -> None:
    """Relative submodule links wholly inside the moved tree remain valid after relocation."""
    value = item.read_text("utf-8").strip()
    if not value.startswith("gitdir:"):
        return
    reference = Path(value[7:].strip())
    directory = (item.parent / reference).resolve()
    if reference.is_absolute() or not directory.is_relative_to(root.resolve()) or not directory.is_dir():
        raise ValueError(f"Git 链接指向项目外部或绝对路径：{item.relative_to(root)}。请保留原目录使用。")
    common = directory / "commondir"
    if common.exists():
        raise ValueError(f"Git linked worktree 需要单独迁移：{item.relative_to(root)}。请保留原目录使用。")
    config = configparser.RawConfigParser(strict=False, allow_no_value=True)
    try:
        config.read(directory / "config", encoding="utf-8")
        worktree = config.get("core", "worktree", fallback="") or ""
        if worktree.startswith('"'):
            worktree = str(json.loads(worktree))
    except (configparser.Error, ValueError) as exc:
        raise ValueError(f"无法验证 Git 工作路径：{item.relative_to(root)}。请保留原目录使用。") from exc
    if worktree and (Path(worktree).is_absolute() or (directory / worktree).resolve() != item.parent.resolve()):
        raise ValueError(f"Git 工作路径不能随目录移动：{item.relative_to(root)}。请保留原目录使用。")
    _validate_git_directory(directory, root)


def _stopped(root: Path) -> None:
    for name in ("logs/anelf.pid", "logs/anelf_guardian.pid", "logs/manager/runtime.json", "logs/manager/connection.json"):
        item = root / name
        if item.exists():
            raw = item.read_text("utf-8")
            pid = json.loads(raw).get("pid", 0) if item.suffix == ".json" else int(raw.strip() or "0")
            if isinstance(pid, int) and pid_alive(pid):
                raise RuntimeError("项目服务仍在运行，迁移未执行。请先安全关闭服务。")


def _inventory(root: Path, *, validate_git: bool = True) -> dict[str, tuple[int, int, int, str]]:
    result: dict[str, tuple[int, int, int, str]] = {}
    def unreadable(error: OSError) -> None:
        raise error

    for parent, folders, files in os.walk(root, followlinks=False, onerror=unreadable):
        for name in [*folders, *files]:
            item = Path(parent) / name
            if item.relative_to(root).as_posix() in _LOCK_FILES:
                continue
            info = item.lstat()
            link = stat.S_ISLNK(info.st_mode) or is_junction(item, info)
            if not (link or stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f"无法安全迁移特殊文件：{item}")
            if name == ".git" and validate_git:
                if item.is_file():
                    validate_git_link(item, root)
                elif item.is_dir():
                    _validate_git_directory(item, root)
            result[item.relative_to(root).as_posix()] = (
                info.st_mode, info.st_size, info.st_mtime_ns, os.readlink(item) if link else "",
            )
            if link and name in folders:
                folders.remove(name)
    return result


def _remove_tree(root: Path) -> None:
    """Remove a verified temporary tree, including Windows read-only Git objects."""
    def writable(function: Callable[..., Any], name: str, error: BaseException) -> None:
        if os.name != "nt" or not isinstance(error, PermissionError):
            raise error
        os.chmod(name, stat.S_IWRITE)
        function(name)

    if sys.version_info >= (3, 12):
        shutil.rmtree(root, onexc=writable)
    else:
        shutil.rmtree(root, onerror=lambda function, name, exc_info: writable(function, name, exc_info[1]))


def _preferences(data: Path, source: Path, target: Path, token: str) -> None:
    file = data / "bootstrap.json"
    value = json.loads(file.read_text("utf-8")) if file.exists() else {}
    value.update(root=str(target), configured=False, projectChoice="existing")
    write_json(file, value)
    file = data / "projects.json"
    entries = json.loads(file.read_text("utf-8")) if file.exists() else []
    entries = [entry for entry in entries if Path(entry["root"]).resolve() not in (source, target)]
    entries.append({"root": str(target), "realRoot": str(target), "owned": False, "id": token})
    write_json(file, entries)


def _prepare_target(target: Path, source: Path, token: str, links: dict[str, Link | str] | None = None) -> None:
    state = target / "logs/manager"
    saved = state / "migration-backups" / token
    venv = target / ".venv"
    if venv.exists():
        saved.mkdir(parents=True, exist_ok=True)
        venv.rename(saved / "venv")
    restore_links(target, environment_links(target, saved / "venv", links or {})
                  if (saved / "venv").exists() else links or {}, token)
    # An imported project never inherits another installation's deletion ownership.
    ownership = state / "ownership.json"
    if ownership.exists():
        saved.mkdir(parents=True, exist_ok=True)
        ownership.rename(saved / "ownership.json")
    write_json(state / "installation.json", {"ready": False})
    write_json(state / "migration.json", {"id": token, "source": str(source),
               "environment_backup": str((saved / "venv").relative_to(target)) if (saved / "venv").exists() else ""})


def recover(data: Path) -> str | None:
    """Complete a published move, or restore its original directory after interruption."""
    file = data / "migration.json"
    if not file.exists():
        return None
    record = json.loads(file.read_text("utf-8"))
    source, target, staging, backup = (Path(record[key]) for key in ("source", "target", "staging", "backup"))
    token = record["id"]
    if (staging.parent != target.parent or backup.parent != source.parent
            or staging.name != f".anelf-transfer-{token}" or backup.name != f".anelf-original-{token}"
            or source == target or source in target.parents or target in source.parents):
        raise RuntimeError("迁移记录路径异常，请保留文件并检查。")
    if any(item.is_symlink() or is_junction(item) for item in (source, target, staging, backup)):
        raise RuntimeError("迁移目录被链接替换，请保留文件并检查。")
    marker = target / "logs/manager/migration.json"
    published = marker.is_file() and json.loads(marker.read_text("utf-8")).get("id") == token
    if not published and (record.get("mode") == "rename" or record.get("verified")) and target.is_dir() and not source.exists():
        info = target.stat()
        if [info.st_dev, info.st_ino] != record.get("identity"):
            raise RuntimeError("迁移目标发生变化，未执行恢复或删除。")
        _prepare_target(target, source, token, record.get("links"))
        published = True
    if published:
        relocate_project_config(source, target, record.get("config_dir", "config"), record.get("data_dir", ""))
        _preferences(data, source, target, token)
        if backup.exists():
            _remove_tree(backup)
        (data / f".anelf-transfer-{token}.sqlite3").unlink(missing_ok=True)
        file.unlink()
        return str(target)
    if backup.exists():
        if source.exists():
            raise RuntimeError(f"原路径被重新创建；原项目保留在 {backup}，请检查后重试。")
        backup.rename(source)
    if record.get("resumable") and source.is_dir() and staging.is_dir():
        info = staging.stat()
        if [info.st_dev, info.st_ino] != record.get("staging_identity"):
            raise RuntimeError("迁移临时目录发生变化，已保留全部文件，请检查。")
        return None
    if staging.exists():
        _remove_tree(staging)
    file.unlink()
    return None


def _sync_tree(staging: Path, before: dict[str, tuple[int, int, int, str]],
               links: dict[str, Link], check: Callable[[], None]) -> None:
    """Reconcile only a journal-owned staging tree, never following directory links."""
    previous = _inventory(staging, validate_git=False)
    for relative, (mode, _size, _mtime, link) in reversed(previous.items()):
        check()
        wanted = before.get(relative)
        if wanted and stat.S_IFMT(mode) == stat.S_IFMT(wanted[0]) and link == wanted[3]:
            continue
        item = staging / relative
        if is_junction(item) or stat.S_ISDIR(mode) and not link:
            item.rmdir()
        else:
            try:
                item.unlink()
            except PermissionError:
                if link or not stat.S_ISREG(mode):
                    raise
                item.chmod(mode | stat.S_IWRITE)
                item.unlink()
    for relative, (mode, _size, _mtime, link) in before.items():
        check()
        item = staging / relative
        if stat.S_ISDIR(mode) and not link:
            item.mkdir(exist_ok=True)
        elif link and not os.path.lexists(item):
            create_link(item, links[relative], original=True)


def migrate(source: Path, target: Path, data: Path, report: Report, cancel: Path) -> str:
    """Rename on one volume; copy and verify only when crossing filesystem boundaries."""
    data = data.resolve()
    recovered = recover(data)
    if recovered:
        return recovered
    source = validate_project(source, moving=True)
    target = target.resolve()
    if (source == target or source in target.parents or target in source.parents or source == data
            or source in data.parents or target == data or target in data.parents):
        raise ValueError("原目录与目标目录不能相同、互相包含或覆盖 APP 数据目录。")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("目标目录已有内容，请选择空目录；不会合并或覆盖现有文件。")
    _stopped(source)
    # The packaged worker runs outside the checkout; direct CLI use must also leave it.
    if Path(sys.executable).resolve().is_relative_to(source) or Path.cwd().resolve().is_relative_to(source):
        raise RuntimeError("迁移程序正在使用原项目目录，请从独立安装的 APP 迁移，或在项目外使用独立 Python 执行。")
    check_move_access(source)
    locks = [HostLock(source / name) for name in (
        "logs/project-operation.lock", "logs/manager/manager.lock", "logs/anelf.pid.lock",
    )]
    token = uuid.uuid4().hex
    staging, backup = target.parent / f".anelf-transfer-{token}", source.parent / f".anelf-original-{token}"
    journal = data / "migration.json"
    record: dict[str, Any] = {"id": token, "source": str(source), "target": str(target),
                              "staging": str(staging), "backup": str(backup), "mode": "copy",
                              "config_dir": os.environ.get("ANELF_CONFIG_DIR") or "config",
                              "data_dir": os.environ.get("ANELF_DATA_DIR", "")}
    resuming = journal.exists()
    if resuming:
        record = json.loads(journal.read_text("utf-8"))
        if Path(record["source"]) != source or Path(record["target"]) != target or not record.get("resumable"):
            raise RuntimeError(f"已有未完成的迁移，请选择原路径继续：{record['source']} → {record['target']}。")
        token, staging, backup = record["id"], Path(record["staging"]), Path(record["backup"])

    def check() -> None:
        if cancel.exists():
            raise RuntimeError("Cancelled: 迁移已暂停，原项目及已完成进度保留，可继续迁移。")

    try:
        for lock in locks:
            if not lock.acquire():
                raise RuntimeError("项目正在启动或执行操作，迁移未执行。")
        _stopped(source)
        check()
        report("正在恢复迁移进度" if resuming else "正在检查项目文件", 0, 0)
        target.parent.mkdir(parents=True, exist_ok=True)
        before = _inventory(source)
        links = {name: plan_link(source, target, name, link) for name, (_mode, _size, _time, link) in before.items() if link}
        record["links"] = links
        info = source.stat()
        if not resuming and info.st_dev == target.parent.stat().st_dev:
            if links:
                report("正在检查目录联接与符号链接", 0, 0)
                with tempfile.TemporaryDirectory(prefix=".anelf-links-", dir=target.parent) as probe:
                    for index, link_plan in enumerate(links.values()):
                        check()
                        create_link(Path(probe) / str(index), link_plan, original=True)
            report("同盘快速移动 · 不复制项目文件", 0, 0)
            record.update(mode="rename", identity=[info.st_dev, info.st_ino])
            write_json(journal, record)
            check()
            for lock in locks:
                lock.release()
            _stopped(source)
            if target.exists():
                target.rmdir()
            try:
                source.rename(target)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                journal.unlink()
                record["mode"] = "copy"
                for lock in locks:
                    if not lock.acquire():
                        raise RuntimeError("项目正在执行操作，迁移未执行。") from exc
            else:
                recover(data)
                report("快速移动完成，接下来检查运行环境", 1, 1)
                return str(target)
        report("跨盘迁移 · 正在统计文件大小", 0, 0)
        total = sum(size for mode, size, _mtime, link in before.values() if stat.S_ISREG(mode) and not link)
        existing = sum(size for mode, size, _mtime, link in _inventory(staging, validate_git=False).values()
                       if stat.S_ISREG(mode) and not link) if resuming else 0
        if shutil.disk_usage(target.parent).free < max(0, total - existing) + 512 * 1024**2:
            raise ValueError("目标磁盘空间不足，需要容纳完整项目并预留 512 MiB。")
        data.mkdir(parents=True, exist_ok=True)
        if not resuming:
            write_json(journal, record)
            staging.mkdir()
            info = staging.stat()
            record.update(resumable=True, staging_identity=[info.st_dev, info.st_ino])
        record["verified"] = False
        write_json(journal, record)
        report("正在检查目录联接与符号链接", 0, 0)
        _sync_tree(staging, before, links, check)
        done = 0
        checkpoint = CopyCheckpoint(data / f".anelf-transfer-{token}.sqlite3")
        try:
            for relative, (mode, size, _mtime, link) in before.items():
                check()
                old, new = source / relative, staging / relative
                if not link and not stat.S_ISDIR(mode):
                    if checkpoint.cached(relative, old, new):
                        done += size
                        report("正在复用已完成的迁移文件", done, total)
                        continue

                    def advance(count: int) -> None:
                        nonlocal done
                        done += count
                        report(f"正在迁移 · {relative}", done, total)

                    checkpoint.copy(relative, old, new, check, advance)
            report("正在校验文件完整性", 0, total)
            verified = 0
            for relative, (mode, size, _mtime, link) in before.items():
                check()
                if stat.S_ISREG(mode) and not link:
                    checkpoint.verify(relative, source / relative, staging / relative, check)
                    verified += size
                    report("正在校验文件完整性", verified, total)
        finally:
            checkpoint.close()
        if _inventory(source) != before:
            raise RuntimeError("项目在迁移期间发生变化，已停止迁移；请关闭相关程序后重试。")
        for relative, (mode, _size, _mtime, link) in reversed(before.items()):
            if stat.S_ISDIR(mode) and not link:
                shutil.copystat(source / relative, staging / relative)
        info = staging.stat()
        record.update(verified=True, identity=[info.st_dev, info.st_ino])
        write_json(journal, record)
        check()
        _stopped(source)
        # Windows cannot rename directories containing our open lock handles.
        for lock in locks:
            lock.release()
        report("正在切换项目目录", done, total)
        check_move_access(source)
        source.rename(backup)
        if target.exists():
            target.rmdir()
        staging.rename(target)
        recover(data)
        report("项目迁移完成，接下来检查运行环境", total, total)
        return str(target)
    except BaseException as exc:
        for lock in locks:
            lock.release()
        if journal.exists():
            recover(data)
        if isinstance(exc, OSError) and (getattr(exc, "winerror", None) in {5, 32, 33} or exc.errno == errno.EBUSY):
            raise RuntimeError(f"项目目录或文件被占用，已完成的迁移进度已保留。请关闭使用原目录的编辑器、终端及开发进程，再点击继续迁移。详情：{exc}") from exc
        raise
    finally:
        for lock in locks:
            lock.release()
