"""CI 路由回归，覆盖模块组合、共享件回退和独立门禁。"""

from pathlib import Path

import pytest

from scripts.ci_paths import linux_matrix, select_jobs


def test_backend_push_keeps_coverage_and_all_platform_suites(tmp_path: Path) -> None:
    changed = {"agent/mind/driver.py", "tests/unit/agent/mind/test_background_wait.py"}
    jobs = select_jobs(changed, tmp_path)
    coverage, platform = linux_matrix(jobs["matrix"], changed, push=True)
    assert jobs["python"] and coverage == {"name": "all", "paths": "", "python": "3.11"}
    assert platform["python"] == "3.12" and platform["name"] == "linux-platform"
    paths = platform["paths"].split()
    assert {"tests/integration", "tests/unit/core", "tests/unit/agent/memory", "app/tests"} <= set(paths)
    assert all((Path(__file__).resolve().parents[2] / path).is_dir() for path in paths)


@pytest.mark.parametrize(("paths", "push"), [
    (set(), True), ({"uv.lock"}, True), ({"pyproject.toml"}, True), ({".python-version"}, True),
    ({"launch.py"}, True), ({"scripts/ci_paths.py"}, True), ({"agent/mind/driver.py"}, False),
])
def test_cross_version_boundaries_keep_full_linux_matrix(tmp_path: Path, paths: set[str], push: bool) -> None:
    suites = select_jobs(paths, tmp_path, run_all=not paths)["matrix"]
    assert linux_matrix(suites, paths, push=push) == [
        {"name": "all", "paths": "", "python": version} for version in ("3.11", "3.12")
    ]


def test_mixed_modules_schedule_each_suite_once(tmp_path: Path) -> None:
    for module in ("entities/ai_desktop", "entities/devops", "channels/http_api"):
        (tmp_path / module / "tests").mkdir(parents=True)
    jobs = select_jobs({
        "entities/ai_desktop/modules/calendar/module.py", "entities/devops/tools.py",
        "entities/devops/tests/test_build.py", "channels/http_api/adapter.py", "acp/server.py",
        "services/vision.py", "web/routers/face.py", "app/launcher.py",
    }, tmp_path)
    assert jobs == {
        "python": True, "frontend": False, "desktop": True,
        "matrix": [
            {"name": "acp", "paths": "tests/unit/acp"},
            {"name": "app", "paths": "app/tests"},
            {"name": "channel-http_api", "paths": "channels/http_api/tests"},
            {"name": "entity-ai_desktop", "paths": "entities/ai_desktop tests/unit/entities"},
            {"name": "entity-devops", "paths": "entities/devops"},
            {"name": "services", "paths": "tests/unit/services"},
            {"name": "web", "paths": "tests/unit/web tests/integration/web"},
        ],
    }


@pytest.mark.parametrize("shared", ["entities/_sdk.py", "entities/deleted_module/tool.py"])
def test_shared_or_deleted_module_replaces_individual_suites(tmp_path: Path, shared: str) -> None:
    (tmp_path / "entities/devops/tests").mkdir(parents=True)
    (tmp_path / "channels/http_api/tests").mkdir(parents=True)
    jobs = select_jobs({shared, "entities/devops/tools.py", "channels/http_api/tools.py",
                        "channels/_shared/base.py"}, tmp_path)
    assert jobs["matrix"] == [
        {"name": "acp", "paths": "tests/unit/acp"},
        {"name": "channels-all", "paths": "channels"},
        {"name": "entities-all", "paths": "entities tests/unit/entities"},
    ]


@pytest.mark.parametrize(("path", "python", "frontend", "desktop", "suite"), [
    ("docs/guide\nlaunch.py.md", False, False, False, ""),
    ("entities/devops/panels/locales/含 空格.json", False, True, False, ""),
    ("channels/qqbot/frontend/panel.tsx", False, True, False, ""),
    ("channels/minecraft/mcp/runtime/action-tools.mjs", False, False, False, "channel-minecraft"),
    ("app/desktop/pnpm-lock.yaml", False, False, True, ""),
    ("app/downloads.json", False, False, True, "app"),
    ("app/README.md", False, False, False, ""),
    ("scripts/eval_recall_cases.json", False, False, False, "memory-recall-eval"),
    ("core/host_protocol.py", True, False, True, "all"),
    ("start.bat", True, False, False, "all"),
    (".python-version", True, False, False, "all"),
    ("scripts/unknown.py", True, False, False, "all"),
    ("scripts/ci_paths.py", True, True, True, "all"),
])
def test_path_selects_gates(tmp_path: Path, path: str, python: bool, frontend: bool, desktop: bool, suite: str) -> None:
    (tmp_path / "channels/minecraft/tests").mkdir(parents=True)
    jobs = select_jobs({path}, tmp_path)
    assert (jobs["python"], jobs["frontend"], jobs["desktop"]) == (python, frontend, desktop)
    assert [entry["name"] for entry in jobs["matrix"]] == ([suite] if suite else [])
    if suite != "all":
        assert linux_matrix(jobs["matrix"], {path}, push=True) == [
            {**entry, "python": version} for entry in jobs["matrix"] for version in ("3.11", "3.12")
        ]


def test_missing_baseline_runs_all_gates_even_for_empty_input(tmp_path: Path) -> None:
    assert select_jobs(set(), tmp_path, run_all=True) == {
        "python": True, "frontend": True, "desktop": True, "matrix": [{"name": "all", "paths": ""}],
    }
