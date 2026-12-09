"""Rebase the project's persisted storage locations before publishing a moved checkout."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from app.migration_links import plain_path
from core.host_protocol import write_json

_PATH_FIELDS = {
    "app_config.json": ("data_root", "workspace_root", "context_audit_dir", "mind_config_path",
                        "personas_dir", "personas_config_path", "mcp_config_path", "sqlite_path"),
    "cognee.json": ("data_root",),
    "pending-migration.json": ("source", "target"),
}


def _path_fields(name: str, document: dict[str, object]) -> Iterator[tuple[dict[str, object], str]]:
    for key in _PATH_FIELDS.get(name, ()):
        yield document, key
    if name == "storage_volumes.json":
        volumes = document.get("volumes")
        if isinstance(volumes, dict):
            for volume in volumes.values():
                if isinstance(volume, dict) and str(volume.get("backend") or "local").strip() in {"", "local"}:
                    yield volume, "path"
    if name == ".pending-restore.json":
        entries = document.get("entries")
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    yield entry, "staged_path"


def _moved_path(value: str, source: Path, target: Path) -> Path | None:
    path = plain_path(Path(os.path.normpath(value)))
    if path.is_relative_to(source):
        return target / path.relative_to(source)
    return None


def _relocate_file(file: Path, source: Path, target: Path) -> dict[str, object]:
    # A linked config may belong to another project. Internal links keep their identity.
    if not file.is_relative_to(target):
        return {}
    path = file.resolve()
    if not path.is_relative_to(target) or not path.is_file():
        return {}
    try:
        document = json.loads(path.read_text("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Preserve unrecognised or user-edited files byte for byte.
        return {}
    if not isinstance(document, dict):
        return {}
    changed = False
    for section, key in _path_fields(file.name, document):
        value = section.get(key)
        if isinstance(value, str):
            moved = _moved_path(value, source, target)
            if moved is not None:
                section[key] = str(moved)
                changed = True
    if changed:
        write_json(path, document, indent=2, mode=stat.S_IMODE(path.stat().st_mode))
    return document


def relocate_project_config(source: Path, target: Path, config_dir: str, data_dir: str) -> None:
    """Replay only project-owned path fields. Relative and external locations keep their meaning."""
    source = Path(plain_path(source))
    configured = _moved_path(config_dir, source, target) or target / config_dir
    for config in dict.fromkeys((target / "config", configured)):
        settings = _relocate_file(config / "app_config.json", source, target)
        for name in ("cognee.json", "storage_volumes.json", "pending-migration.json"):
            _relocate_file(config / name, source, target)
        data_root = data_dir or settings.get("data_root")
        root = config / "memory"
        if isinstance(data_root, str) and data_root.strip():
            root = _moved_path(data_root, source, target) or target / data_root
        _relocate_file(root / "backups/volumes/.pending-restore.json", source, target)
