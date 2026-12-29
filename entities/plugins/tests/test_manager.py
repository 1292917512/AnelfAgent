"""插件管理器编排测试（安装/升级/移除/启停/市场，本地源为主）。"""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from core.plugins.manifest import PluginError
from core.plugins.store import plugin_payload_dir


class TestInstallFromSource:
    def test_install_local(self, manager, plugin_env):
        pkg = plugin_env.make_plugin("demo")
        record = manager.install_from_source(str(pkg))
        assert record.name == "demo"
        assert record.version == "1.0.0"
        assert record.sha  # 本地源有内容指纹
        assert plugin_payload_dir("demo").is_dir()
        # 组件已激活并回写记录
        assert record.skills == ["demo_skill"]
        assert record.tools == ["demo_ping"]
        assert record.mcp_servers == ["demo_srv"]

    def test_install_twice_rejected(self, manager, plugin_env):
        pkg = plugin_env.make_plugin("demo")
        manager.install_from_source(str(pkg))
        with pytest.raises(PluginError, match="已安装"):
            manager.install_from_source(str(pkg))

    def test_missing_manifest_rejected(self, manager, tmp_path):
        bare = tmp_path / "bare"
        bare.mkdir()
        with pytest.raises(PluginError, match="清单"):
            manager.install_from_source(str(bare))

    def test_missing_path_rejected(self, manager):
        with pytest.raises(PluginError, match="不存在"):
            manager.install_from_source("/nonexistent/path/xyz")

    def test_dotdir_format_manifest(self, manager, plugin_env):
        pkg = plugin_env.make_plugin("legacy", manifest_format="dotdir")
        record = manager.install_from_source(str(pkg))
        assert record.name == "legacy"


class TestUpgrade:
    def test_no_change(self, manager, plugin_env):
        pkg = plugin_env.make_plugin("demo")
        manager.install_from_source(str(pkg))
        _, changed = manager.upgrade("demo")
        assert changed is False

    def test_version_change(self, manager, plugin_env):
        pkg = plugin_env.make_plugin("demo")
        manager.install_from_source(str(pkg))
        manifest = json.loads((pkg / "plugin.json").read_text(encoding="utf-8"))
        manifest["version"] = "2.0.0"
        (pkg / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        record, changed = manager.upgrade("demo")
        assert changed is True
        assert record.version == "2.0.0"
        # 升级后组件仍在
        assert record.tools == ["demo_ping"]

    def test_upgrade_not_installed(self, manager):
        with pytest.raises(PluginError, match="未安装"):
            manager.upgrade("ghost")


class TestRemove:
    def test_remove_recycles(self, manager, plugin_env):
        from core.entity import EntityRegistry

        pkg = plugin_env.make_plugin("demo")
        manager.install_from_source(str(pkg))
        manager.remove("demo")
        assert manager.get_plugin("demo") is None
        assert not plugin_payload_dir("demo").exists()
        assert EntityRegistry.get("demo_ping") is None
        assert EntityRegistry.get("plugin:demo") is None
        assert not (plugin_env.skills_dir / "demo_skill").exists()
        assert "demo_srv" not in plugin_env.read_mcp_servers()

    def test_remove_not_installed(self, manager):
        with pytest.raises(PluginError, match="未安装"):
            manager.remove("ghost")


class TestToggle:
    def test_disable_and_enable(self, manager, plugin_env):
        from core.entity import EntityRegistry

        pkg = plugin_env.make_plugin("demo")
        manager.install_from_source(str(pkg))
        record = manager.toggle("demo", False)
        assert record.enabled is False
        assert EntityRegistry.get("demo_ping") is None
        assert "demo_srv" not in plugin_env.read_mcp_servers()
        record = manager.toggle("demo", True)
        assert record.enabled is True
        assert EntityRegistry.get("demo_ping") is not None
        assert "demo_srv" in plugin_env.read_mcp_servers()


class TestMarketplace:
    def _make_marketplace(self, plugin_env, plugins=("alpha", "beta")) -> str:
        root = plugin_env.root / "market"
        (root / ".agents" / "plugins").mkdir(parents=True)
        entries = []
        for name in plugins:
            pkg = plugin_env.make_plugin(name)
            # 市场内插件放在 <root>/plugins/<name>
            target = root / "plugins" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            import shutil
            shutil.copytree(pkg, target)
            entries.append({
                "name": name,
                "source": {"source": "local", "path": f"./plugins/{name}"},
                "category": "工具",
                "policy": {"installation": "AVAILABLE"},
            })
        (root / ".agents" / "plugins" / "marketplace.json").write_text(
            json.dumps({"name": "local-mart", "plugins": entries}), encoding="utf-8")
        return str(root)

    def test_add_and_search(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        markets = manager.list_marketplaces()
        assert markets[0]["name"] == "mart"
        assert markets[0]["plugin_count"] == 2
        results = manager.search("alpha")
        assert len(results) == 1
        assert results[0]["name"] == "alpha"
        assert results[0]["installed"] is False

    def test_incomplete_catalog_never_selects_a_source_or_advances_an_offset(self, manager, plugin_env) -> None:
        slow = plugin_env.root / "other" / "marketplace.json"
        slow.parent.mkdir()
        catalog = json.dumps({"name": "other", "plugins": [{"name": "alpha", "source": "./alpha"}]})
        slow.write_text(catalog, encoding="utf-8")
        manager.add_marketplace("other", str(slow))
        manager.add_marketplace("ready", self._make_marketplace(plugin_env))
        first = manager.search_page("", "", 0, 1)
        assert first["next_offset"] == 1 and first["catalog_version"]

        slow.write_text("{", encoding="utf-8")
        partial = manager.search_page("", "", 0, 1)
        assert partial["count"] == 2 and partial["plugins"][0]["marketplace"] == "ready"
        assert partial["next_offset"] is None and not partial["catalog_version"] and "other" in partial["errors"]
        lost = manager.search_page("", "", 1, 1, first["catalog_version"])
        assert lost["restart_required"] and not lost["plugins"] and lost["next_offset"] is None
        with pytest.raises(PluginError, match="目录不完整.*ready.*marketplace"):
            manager.install("alpha")
        assert manager.inspect("alpha")["status"] == "unverified"
        assert not manager.list_plugins()
        plugin, source = manager.catalogs.resolve_entry("alpha", "ready")
        assert (plugin.name, source.name) == ("alpha", "ready")
        with pytest.raises(PluginError, match="目录不完整"):
            manager.catalogs.resolve_entry("absent", "")

        slow.write_text(catalog, encoding="utf-8")
        with pytest.raises(PluginError, match="多个市场"):
            manager.catalogs.resolve_entry("alpha", "")
        next_page = manager.search_page("", "", 1, 2, first["catalog_version"])
        assert [(item["marketplace"], item["name"]) for item in first["plugins"] + next_page["plugins"]] == [
            ("other", "alpha"), ("ready", "alpha"), ("ready", "beta"),
        ]
        slow.write_text(catalog.replace("alpha", "gamma"), encoding="utf-8")
        changed = manager.search_page("", "", 1, 1, first["catalog_version"])
        assert changed["restart_required"] and not changed["errors"]
        assert not changed["plugins"] and changed["next_offset"] is None

    def test_install_from_marketplace(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        record = manager.install("alpha")
        assert record.name == "alpha"
        assert record.marketplace == "mart"
        assert manager.search("alpha")[0]["installed"] is True

    def test_remove_marketplace_with_dependents_rejected(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        manager.install("alpha")
        with pytest.raises(PluginError, match="仍有已安装插件"):
            manager.remove_marketplace("mart")

    def test_install_missing_entry(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        with pytest.raises(PluginError, match="未找到插件"):
            manager.install("ghost")

    def test_add_twice_rejected(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        with pytest.raises(PluginError, match="已订阅"):
            manager.add_marketplace("mart", root)

    def test_refresh_local(self, manager, plugin_env):
        root = self._make_marketplace(plugin_env)
        manager.add_marketplace("mart", root)
        results = manager.refresh_marketplaces("mart")
        assert results == {"mart": 2}


def _git(args, cwd):
    import subprocess
    subprocess.run(["git", *args], cwd=str(cwd), check=True,
                   capture_output=True, env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                                             "HOME": str(cwd)})


class TestGitSource:
    @pytest.fixture()
    def git_repo(self, plugin_env, tmp_path):
        """本地 git 仓库形式的插件包。"""
        import shutil
        pkg = plugin_env.make_plugin("gitplug")
        repo = tmp_path / "gitrepo"
        shutil.copytree(pkg, repo)
        _git(["init", "-q"], repo)
        _git(["add", "-A"], repo)
        _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "v1"], repo)
        return repo

    def test_install_from_git(self, manager, git_repo):
        record = manager.install_from_source(f"file://{git_repo}")
        assert record.name == "gitplug"
        assert record.source_type == "git"
        assert len(record.sha) == 40
        assert record.tools == ["gitplug_ping"]

    def test_upgrade_detects_new_commit(self, manager, git_repo):
        manager.install_from_source(f"file://{git_repo}")
        _, changed = manager.upgrade("gitplug")
        assert changed is False
        # 新提交后升级生效
        import json
        manifest = json.loads((git_repo / "plugin.json").read_text(encoding="utf-8"))
        manifest["version"] = "2.0.0"
        (git_repo / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
        _git(["add", "-A"], git_repo)
        _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "v2"], git_repo)
        record, changed = manager.upgrade("gitplug")
        assert changed is True
        assert record.version == "2.0.0"

    def test_git_marketplace(self, manager, git_repo, plugin_env, tmp_path):
        import json
        mart_repo = tmp_path / "martrepo"
        mart_repo.mkdir()
        (mart_repo / "marketplace.json").write_text(json.dumps({
            "name": "git-mart",
            "plugins": [{
                "name": "gitplug",
                "source": {"source": "git", "url": f"file://{git_repo}"},
            }],
        }), encoding="utf-8")
        _git(["init", "-q"], mart_repo)
        _git(["add", "-A"], mart_repo)
        _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "m1"], mart_repo)
        manager.add_marketplace("gmart", f"file://{mart_repo}")
        assert manager.list_marketplaces()[0]["plugin_count"] == 1
        record = manager.install("gitplug")
        assert record.marketplace == "gmart"
        # 刷新（pull 无变更也正常返回条目数）
        assert manager.refresh_marketplaces("gmart") == {"gmart": 1}
        (mart_repo / "marketplace.json").write_text("{", encoding="utf-8")
        _git(["add", "-A"], mart_repo)
        _git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "invalid catalog"], mart_repo)
        errors = {}
        assert manager.refresh_marketplaces("gmart", errors=errors) == {"gmart": -1}
        assert "gmart" in errors
        assert manager.search("", "gmart")[0]["name"] == "gitplug"


class TestNameFallback:
    def test_manifest_without_name_uses_dir(self, manager, plugin_env):
        """清单缺省 name 字段时按插件目录名回退。"""
        pkg = plugin_env.make_plugin("dirnamed", skill=False, mcp=False, tools=False)
        (pkg / "plugin.json").write_text('{"version": "0.1.0"}', encoding="utf-8")
        record = manager.install_from_source(str(pkg))
        assert record.name == "dirnamed"


class TestMarketplaceFileDiscovery:
    @pytest.mark.usefixtures("plugin_env")
    async def test_page_keeps_ready_sources_and_shares_slow_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """分页只等一份预算，安装解析仍须发现迟到的同名条目。"""
        from core.plugins import PluginManager
        from core.plugins.store import MarketplaceSource, PluginRegistry

        defaults = tuple(MarketplaceSource(name, "github-topic", url=f"https://github.com/topics/{name}")
                         for name in ("slow", "ready"))
        manager = PluginManager(PluginRegistry(defaults=defaults))
        started, release = threading.Event(), threading.Event()
        calls: list[str] = []

        def load(name: str, url: str, directory: Path) -> None:
            calls.append(name)
            if name == "slow":
                started.set()
                assert release.wait(5), "浏览不应等待慢源结束"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "marketplace.json").write_text(json.dumps({
                "name": name, "plugins": [{"name": "sample", "source": {"source": "github", "repo": f"a/{name}"}}],
            }), encoding="utf-8")

        monkeypatch.setattr("core.plugins.catalog.refresh_topic", load)
        assert (await asyncio.to_thread(manager.search_page, "", "ready", 0, 10))["count"] == 1
        monkeypatch.setattr("core.plugins.manager._BROWSE_SECONDS", 0.5)
        try:
            page = await asyncio.to_thread(manager.search_page, "", "", 0, 10)
            assert started.is_set() and page["count"] == 1
            assert page["plugins"][0]["marketplace"] == "ready"
            assert set(page["errors"]) == {"slow"}
            pending = await asyncio.to_thread(manager.search_page, "", "slow", 0, 10)
            assert pending["count"] == 0 and "slow" in pending["errors"]
            assert calls == ["ready", "slow"]
            manager.catalogs.quiesce()
            with pytest.raises(PluginError, match="正在停止"):
                manager.search_page("", "ready", 0, 10)
            drain = asyncio.create_task(manager.catalogs.drain())
            await asyncio.sleep(0)
            assert not drain.done()
        finally:
            release.set()
        await drain
        manager.catalogs.start()
        with pytest.raises(PluginError, match="多个市场"):
            await asyncio.to_thread(manager.install_package, name="sample")
        assert [item["marketplace"] for item in await asyncio.to_thread(manager.search)] == ["slow", "ready"]
        assert calls == ["ready", "slow"]

    @pytest.mark.usefixtures("plugin_env")
    def test_page_rechecks_enabled_source_after_load(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from core.plugins import PluginManager
        from core.plugins.store import MarketplaceSource, PluginRegistry

        source = MarketplaceSource("feed", "github-topic", url="https://github.com/topics/feed")
        manager = PluginManager(PluginRegistry(defaults=(source,)))

        def load(name: str, url: str, directory: Path) -> None:
            manager.toggle_marketplace(name, False)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "marketplace.json").write_text(json.dumps({
                "name": name, "plugins": [{"name": "late", "source": {"source": "github", "repo": "a/b"}}],
            }), encoding="utf-8")

        monkeypatch.setattr("core.plugins.catalog.refresh_topic", load)
        page = manager.search_page("", "", 0, 10)
        assert page["plugins"] == [] and "feed" in page["errors"]
        assert not manager.search("")
        manager.toggle_marketplace("feed", True)
        assert manager.search_page("", "feed", 0, 10)["count"] == 1

    def test_lazy_defaults_keep_cached_results_and_persist_toggles(self, plugin_env, monkeypatch):
        from core.plugins import PluginManager
        from core.plugins.store import MarketplaceSource, PluginRegistry

        defaults = tuple(MarketplaceSource(n, "github-topic", url=f"https://github.com/topics/{n}")
                         for n in ("primary", "secondary"))
        registry = PluginRegistry(defaults=defaults)
        manager = PluginManager(registry)
        calls = []

        def refresh(name, url, directory):
            calls.append(name)
            if name == "secondary" or calls.count(name) > 1:
                raise PluginError("offline")
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "marketplace.json").write_text(json.dumps({
                "name": name, "plugins": [{"name": "sample", "source": {"source": "github", "repo": "a/b"}}]
            }), encoding="utf-8")

        monkeypatch.setattr("core.plugins.catalog.refresh_topic", refresh)
        assert [s["name"] for s in manager.list_marketplaces() if s["enabled"] and s["pending"]] == ["primary", "secondary"]
        assert not calls
        assert manager.search_page("", "primary", 0, 10)["count"] == 1
        assert calls == ["primary"]
        assert manager.search_page("", "", 0, 10)["errors"] == {"secondary": "offline"}
        assert manager.refresh_marketplaces("primary") == {"primary": -1}
        assert manager.search("", "primary")[0]["name"] == "sample"
        manager.toggle_marketplace("primary", False)
        fresh = PluginManager(PluginRegistry(defaults=defaults))
        with pytest.raises(PluginError, match="停用"):
            fresh.install("sample", "primary")
        assert fresh.list_marketplaces()[0]["enabled"] is False
        fresh.toggle_marketplace("primary", True)
        assert fresh.search("", "primary")[0]["name"] == "sample"
        assert calls.count("primary") == 2

    def test_inline_skill_bundles_sharing_a_source(self, manager, plugin_env):
        pkg = plugin_env.root / "bundles"
        catalog = pkg / "marketplace.json"
        entries = []
        for name in ("alpha", "beta"):
            skill = pkg / "skills" / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"---\nname: {name}\n---\n{name}", encoding="utf-8")
            entries.append({"name": name, "strict": False, "source": "./", "skills": [f"./skills/{name}"]})
        catalog.write_text(json.dumps({"name": "examples", "plugins": entries}), encoding="utf-8")
        manager.add_marketplace("examples", str(catalog))
        assert manager.install("alpha", "examples").skills == ["alpha"]
        assert [entry["installed"] for entry in manager.search("", "examples")] == [True, False]
        assert manager.upgrade("alpha")[1] is False
        assert manager.install("beta", "examples").skills == ["beta"]

    @pytest.mark.parametrize("layout", [".agents/plugins", ".claude-plugin", ".cursor-plugin", ".atomcode-plugin"])
    @pytest.mark.parametrize("use_file", [False, True])
    def test_dotdir_marketplace(self, manager, plugin_env, layout, use_file):
        """订阅目录或直接订阅其中的市场清单，都从仓库根解析插件路径。"""
        root = plugin_env.root / "mart_dot"
        catalog = root / layout / "marketplace.json"
        catalog.parent.mkdir(parents=True)
        pkg = plugin_env.make_plugin("dotplug")
        import shutil
        target = root / "plugins" / "dotplug"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(pkg, target)
        catalog.write_text(json.dumps({
            "name": "dot-mart",
            "plugins": [{"name": "dotplug", "source": "./plugins/dotplug"}],
        }), encoding="utf-8")
        manager.add_marketplace("dotmart", str(catalog if use_file else root))
        assert manager.list_marketplaces()[0]["plugin_count"] == 1
        record = manager.install("dotplug")
        assert record.name == "dotplug"
