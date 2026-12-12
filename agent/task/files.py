"""任务名称在所有文件夹中唯一，执行历史与调度均以该名称为键。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from core.file_utils import atomic_write_text


def definition_path(root: Path, name: str, folder: str = "") -> Path:
    if not name or "/" in name or "\\" in name or name in {".", ".."} or name.endswith(".handoff"):
        raise ValueError("非法的任务名称")
    path = (root / folder / f"{name}.json").resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("非法的任务文件夹路径")
    return path


def definition_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.json")):
        if not path.name.endswith(".handoff.json") and path.is_file() and path.resolve().is_relative_to(root.resolve()):
            yield path


def locate_definition(root: Path, name: str) -> Path:
    """按定义名定位，损坏的同名文件也占位，禁止覆盖或误删。"""
    default = definition_path(root, name)
    matches = []
    for path in definition_files(root):
        try:
            data = json.loads(path.read_text("utf-8"))
        except json.JSONDecodeError:
            data = {}
        declared = data.get("name") if isinstance(data, dict) else None
        if declared == name or not declared and path.stem == name:
            matches.append(path)
        elif path.stem == name:
            raise ValueError(f"任务文件 {path.relative_to(root)} 的定义名与文件名不一致")
    if len(matches) > 1:
        names = "、".join(str(path.relative_to(root)) for path in matches)
        raise ValueError(f"任务名称冲突 [{name}]，请核对 {names}")
    return matches[0] if matches else default


def write_definition(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
