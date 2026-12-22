"""把 Git 的 NUL 分隔路径转换为 GitHub Actions 的门禁开关和 pytest 矩阵。"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import TypedDict

CI_FILES = {".github/workflows/ci.yml", "scripts/ci_paths.py", "scripts/check.sh"}
BACKEND_FILES = {
    ".python-version", "pyproject.toml", "uv.lock", "launch.py", "conftest.py",
    "start.sh", "restart.sh", "stop.sh", "start.bat", "scripts/launch_agent.sh",
}
RECALL_FILES = {
    "scripts/eval_memory_recall.py", "scripts/eval_recall_cases.json",
    "scripts/eval_recall_cases.example.json",
}
DESKTOP_FILES = {
    ".github/workflows/launcher-release.yml", "pyproject.toml", "core/host_protocol.py", "core/host_control.py",
}
APP_DATA = {
    "app/downloads.json", "app/install-requirements.json", "app/repositories.json",
    "app/tool-releases.json", "app/runtime-requirements.txt",
}
LINUX_PLATFORM_PATHS = (
    "tests/integration", "tests/unit/core", "tests/unit/agent/hooks", "tests/unit/agent/memory",
    "entities/filesystem", "entities/ssh", "entities/vault", "app/tests",
)
FRONTEND = re.compile(
    r"^web/frontend/|^channels/[^/]+/frontend/|^entities/.+\.(?:tsx?|mts|css)\Z"
    r"|^entities/[^/]+/panels/|^(?:eslint\.config\.mjs|\.nvmrc)\Z",
    re.DOTALL,
)


class Gates(TypedDict):
    python: bool
    frontend: bool
    desktop: bool
    matrix: list[dict[str, str]]


def _module_suites(changed: set[str], group: str, root: Path) -> dict[str, str]:
    """同一组的共享件、已删除模块或无独立测试目录的模块由该组全量覆盖。"""
    modules = sorted({p.split("/")[1] for p in changed if p.startswith(group + "/")})
    suites: dict[str, str] = {}
    for module in modules:
        target = f"{group}/{module}"
        if (
            not module.isascii() or not module.isidentifier() or module.startswith("_")
            or not (root / target / "tests").is_dir()
        ):
            suites = {f"{group}-all": group}
            break
        if group == "entities":
            suites[f"entity-{module}"] = target  # 收集组件子包中的 tests/
        else:
            suites[f"channel-{module}"] = f"{target}/tests"
    if group == "entities" and suites:
        suites[next(iter(suites))] += " tests/unit/entities"
    return suites


def _test_suites(changed: set[str], root: Path) -> dict[str, str]:
    suites: dict[str, str] = {}
    module_paths: set[str] = set()
    for path in changed:
        if path in BACKEND_FILES or path.startswith(("core/", "agent/", "tests/")):
            return {"all": ""}
        if path in RECALL_FILES:
            suites["memory-recall-eval"] = "tests/unit/agent/memory/test_eval_memory_recall.py"
        elif path in APP_DATA or path.startswith("app/tests/"):
            suites["app"] = "app/tests"
        elif path == "scripts/anelf-acp" or (path.startswith("acp/") and path.endswith(".py")):
            suites["acp"] = "tests/unit/acp"
        elif path.startswith(("channels/", "entities/")):
            if path.endswith(".py") or not (path.endswith(".md") or FRONTEND.match(path)):
                module_paths.add(path)
        elif path.endswith(".py"):
            if path.startswith("services/"):
                suites["services"] = "tests/unit/services"
            elif path.startswith("app/"):
                suites["app"] = "app/tests"
            elif path.startswith("web/") and not path.startswith("web/frontend/"):
                suites["web"] = "tests/unit/web tests/integration/web"
            else:
                return {"all": ""}
    suites.update(_module_suites(module_paths, "entities", root))
    suites.update(_module_suites(module_paths, "channels", root))
    if "channels-all" in suites or "channel-http_api" in suites:
        suites["acp"] = "tests/unit/acp"
    return suites


def select_jobs(changed: set[str], root: Path, *, run_all: bool = False) -> Gates:
    run_all = run_all or bool(CI_FILES & changed)
    suites = {"all": ""} if run_all else _test_suites(changed, root)
    app_changed = any(p.startswith("app/") for p in changed - {"app/README.md", "app/RELEASE_NOTES.md"})
    return {
        "python": run_all or any(p.endswith(".py") or p in BACKEND_FILES for p in changed),
        "frontend": run_all or any(FRONTEND.match(p) for p in changed),
        "desktop": run_all or bool(changed & DESKTOP_FILES) or app_changed,
        "matrix": [{"name": name, "paths": suites[name]} for name in sorted(suites)],
    }


def linux_matrix(suites: list[dict[str, str]], changed: set[str], *, push: bool) -> list[dict[str, str]]:
    """普通推送由 Windows 运行 3.12 单元回归，Linux 补齐平台差异与集成用例。"""
    split = push and bool(changed) and not (changed & (CI_FILES | BACKEND_FILES | APP_DATA))
    matrix = []
    for suite in suites:
        matrix.append({**suite, "python": "3.11"})
        if split and suite["name"] == "all":
            matrix.append({"name": "linux-platform", "paths": " ".join(LINUX_PLATFORM_PATHS), "python": "3.12"})
        else:
            matrix.append({**suite, "python": "3.12"})
    return matrix


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    paths = set() if args.all else {os.fsdecode(p) for p in sys.stdin.buffer.read().split(b"\0") if p}
    jobs = select_jobs(paths, Path.cwd(), run_all=args.all)
    for key, value in jobs.items():
        print(f"{key}={json.dumps(value, separators=(',', ':'))}")
    linux = linux_matrix(jobs["matrix"], paths, push=os.getenv("GITHUB_EVENT_NAME") == "push")
    print(f"linux={json.dumps(linux, separators=(',', ':'))}")
