"""市场目录、订阅与来源解析。目录读取和显式刷新按来源同步。

模型可见：目录不全时保留首页可用结果与失败来源，来源不确定时由调用方指定市场。
Token 影响：翻页附带短版本号，无法续读时增加一条提示。
缓存影响：沿用工具结果通道及本地目录快照，不改变提示前缀。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.log import log
from core.plugins.github_topic import refresh_topic, topic_from_url
from core.plugins.manifest import (
    Marketplace,
    MarketplacePlugin,
    PluginError,
    PluginNotFound,
    parse_marketplace,
    validate_plugin_name,
)
from core.plugins.sources import (
    cleanup_staging,
    fetch_git,
    looks_like_git_url,
    new_staging_dir,
    replacing_payload,
    updating_git_checkout,
)
from core.plugins.status import get_operation_board
from core.plugins.store import MarketplaceSource, PluginRegistry, marketplace_clone_dir

_MARKETPLACE_FILE_CANDIDATES = (
    ".agents/plugins/marketplace.json",
    ".claude-plugin/marketplace.json",
    ".cursor-plugin/marketplace.json",
    ".atomcode-plugin/marketplace.json",
    "marketplace.json",
)


class MarketplaceCatalogs:
    """订阅、刷新与查询公共市场目录；插件运行时由 PluginManager 管理。"""

    def __init__(self, registry: PluginRegistry, lock: threading.RLock) -> None:
        self._registry = registry
        self._lock = lock
        self._preset_locks = {s.name: threading.Lock() for s in registry.list_marketplaces()}
        self._failures: dict[str, tuple[float, str]] = {}
        self._loading: dict[str, Future[Marketplace]] = {}
        self._loading_lock = threading.Lock()
        self._quiescing = threading.Event()

    def start(self) -> None:
        """实体重新装载后恢复目录读取。"""
        self._quiescing.clear()

    def quiesce(self) -> None:
        """停止接收目录请求，尚在排队的来源不再发起下载。"""
        self._quiescing.set()

    async def drain(self) -> None:
        """等待仍可写入本地快照的加载结束，再允许宿主释放实例锁。"""
        self.quiesce()
        with self._loading_lock:
            active = tuple(self._loading.values())
        if active:
            await asyncio.to_thread(wait, active)

    @contextmanager
    def _new_cache(self, source: MarketplaceSource) -> Iterator[Marketplace]:
        """拉取并校验候选快照，订阅写入也成功后才保留它。"""
        staging = new_staging_dir()
        try:
            if source.source_type == "github-topic":
                payload = staging / "topic"
                refresh_topic(source.name, source.url, payload)
            else:
                payload, _ = fetch_git(source.url, source.ref, staging, timeout=45)
            with replacing_payload(payload, marketplace_clone_dir(source.name)):
                yield self.load_catalog(source.name, source)
        finally:
            cleanup_staging(staging)

    def _sync_remote(self, source: MarketplaceSource) -> Marketplace:
        root = marketplace_clone_dir(source.name)
        if not root.exists() or (source.source_type == "git" and not (root / ".git").is_dir()):
            with self._new_cache(source) as catalog:
                return catalog
        if source.source_type == "github-topic":
            refresh_topic(source.name, source.url, root)
            return self.load_catalog(source.name, source)
        with updating_git_checkout(root, source.ref):
            return self.load_catalog(source.name, source)

    def add_marketplace(self, name: str, source: str, ref: str = "") -> MarketplaceSource:
        """订阅 GitHub Topic、Git 仓库或本地目录，校验快照后写入注册表。"""
        validate_plugin_name(name)
        if not source.strip():
            raise PluginError("请提供市场的 Git 仓库、本地目录或 GitHub Topic 地址")
        with get_operation_board().track("订阅市场", name):
            with self._lock:
                if self._registry.get_marketplace(name) is not None:
                    raise PluginError(f"市场 '{name}' 已订阅")
                source_type = "git" if looks_like_git_url(source) else "local"
                if topic_from_url(source):
                    if ref:
                        raise PluginError("GitHub Topic 没有分支或 tag，请清空 ref")
                    source_type = "github-topic"
                record = MarketplaceSource(name=name, source_type=source_type, ref=ref,
                                           url=source if source_type != "local" else "",
                                           path=source if source_type == "local" else "")
                if source_type != "local":
                    with self._new_cache(record):
                        self._registry.upsert_marketplace(record)
                else:
                    self.load_catalog(name, source=record)
                    self._registry.upsert_marketplace(record)
        log(f"市场已订阅: {name} ({source_type}: {source})", tag="插件")
        return record

    def remove_marketplace(self, name: str) -> MarketplaceSource:
        """取消订阅市场；仍有该市场来源的已装插件时拒绝（避免孤儿无法升级）。全程持锁。"""
        with self._lock:
            source = self._registry.get_marketplace(name)
            if source and self._registry.is_builtin(source):
                raise PluginError(f"内置来源 '{name}' 可通过来源开关停用")
            dependents = [p.name for p in self._registry.list_installed()
                          if p.marketplace == name]
            if dependents:
                raise PluginError(
                    f"市场 '{name}' 下仍有已安装插件: {', '.join(dependents)}，请先移除"
                )
            record = self._registry.remove_marketplace(name)
            if record is None:
                raise PluginNotFound(f"市场 '{name}' 未订阅")
            if record.source_type != "local":
                shutil.rmtree(marketplace_clone_dir(name), ignore_errors=True)
        log(f"市场已取消订阅: {name}", tag="插件")
        return record

    def toggle_marketplace(self, name: str, enabled: bool) -> MarketplaceSource:
        """仅更改发现与新安装的可见性，保留已安装插件和快照。"""
        with self._lock:
            source = self._registry.get_marketplace(name)
            if source is None:
                raise PluginNotFound(f"市场 '{name}' 未订阅")
            if source.enabled != enabled:
                source = replace(source, enabled=enabled)
                self._registry.upsert_marketplace(source)
            return source

    def refresh_marketplaces(self, name: str = "", *, errors: dict[str, str] | None = None) -> Dict[str, int]:
        """刷新市场目录（git 市场执行 pull），返回 {市场名: 插件条目数}。"""
        sources = self._sources_for(name)
        results: Dict[str, int] = {}
        for source in sources:
            try:
                lock = self._preset_locks[source.name] if self._registry.is_builtin(source) else self._lock
                with lock, get_operation_board().track("刷新市场", source.name):
                    if self._registry.get_marketplace(source.name) != source:
                        raise PluginError(f"市场订阅已变更: {source.name}")
                    if source.source_type == "local":
                        results[source.name] = len(self.load_catalog(source.name, source).plugins)
                    else:
                        results[source.name] = len(self._sync_remote(source).plugins)
                    self._failures.pop(source.name, None)
            except Exception as e:
                log(f"市场刷新失败: {source.name} - {e}", "ERROR")
                if errors is not None:
                    errors[source.name] = str(e)
                results[source.name] = -1
        return results

    def list_marketplaces(self) -> List[Dict[str, object]]:
        """列出已订阅市场（含目录条目数；目录读取失败为 -1）。"""
        result: List[Dict[str, object]] = []
        for source in self._registry.list_marketplaces():
            try:
                count = len(self.load_catalog(source.name, source=source).plugins)
            except PluginError:
                count = -1
            builtin = self._registry.is_builtin(source)
            pending = builtin and not marketplace_clone_dir(source.name).exists()
            result.append({**source.to_dict(), "builtin": builtin, "pending": pending, "plugin_count": count})
        return result

    def load_catalog(self, name: str,
                     source: Optional[MarketplaceSource] = None) -> Marketplace:
        """读取市场目录（每次从磁盘解析，天然反映外部改动）。"""
        if source is None:
            source = self._registry.get_marketplace(name)
            if source is None:
                raise PluginNotFound(f"市场 '{name}' 未订阅")
        catalog_file, _ = self._locate_catalog_file(source)
        try:
            data = json.loads(catalog_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            raise PluginError(f"市场目录解析失败: {catalog_file} - {e}") from e
        return parse_marketplace(data)

    def _sources_for(self, marketplace: str) -> list[MarketplaceSource]:
        if not marketplace:
            return [s for s in self._registry.list_marketplaces() if s.enabled]
        source = self._registry.get_marketplace(marketplace)
        if source is None:
            raise PluginNotFound(f"市场 '{marketplace}' 未订阅")
        if not source.enabled:
            raise PluginError(f"来源 '{marketplace}' 已停用")
        return [source]

    def _read_active(self, source: MarketplaceSource) -> Marketplace:
        if not self._registry.is_builtin(source):
            return self.load_catalog(source.name, source)
        with self._preset_locks[source.name]:
            if self._quiescing.is_set():
                raise PluginError("市场目录正在停止加载")
            if self._registry.get_marketplace(source.name) != source:
                raise PluginError(f"市场订阅已变更: {source.name}")
            if not marketplace_clone_dir(source.name).exists():
                failure = self._failures.get(source.name)
                if failure and time.monotonic() - failure[0] < 30:
                    raise PluginError(failure[1])
                try:
                    return self._sync_remote(source)
                except (OSError, PluginError) as exc:
                    self._failures[source.name] = (time.monotonic(), str(exc))
                    raise PluginError(str(exc)) from exc
            return self.load_catalog(source.name, source)

    def _submit_read(self, source: MarketplaceSource, pool: ThreadPoolExecutor) -> Future[Marketplace]:
        """只共享内置来源正在进行的读取，完成后仍从磁盘读取最新快照。"""
        with self._loading_lock:
            if self._quiescing.is_set():
                raise PluginError("市场目录正在停止加载")
            if not self._registry.is_builtin(source):
                return pool.submit(self._read_active, source)
            current = self._loading.get(source.name)
            if current is not None:
                return current
            future = pool.submit(self._read_active, source)
            self._loading[source.name] = future

        def forget(done: Future[Marketplace]) -> None:
            with self._loading_lock:
                self._loading.pop(source.name, None)

        future.add_done_callback(forget)
        return future

    def _available_catalogs(
        self, marketplace: str, errors: dict[str, str] | None = None, *, deadline: float | None = None,
    ) -> Iterator[tuple[MarketplaceSource, Marketplace]]:
        sources = self._sources_for(marketplace)
        if not sources:
            return

        def needs_fetch(source: MarketplaceSource) -> bool:
            return self._registry.is_builtin(source) and not marketplace_clone_dir(source.name).exists()

        # 已有目录先读，返回时仍按订阅顺序。慢源完成后自行发布快照，下一次查询可复用。
        pool = ThreadPoolExecutor(max_workers=min(4, len(sources)), thread_name_prefix="catalog")
        try:
            reads = {s.name: self._submit_read(s, pool) for s in sorted(sources, key=needs_fetch)}
        finally:
            pool.shutdown(wait=False)
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        ready, _ = wait(reads.values(), timeout=timeout)
        for source in sources:
            future = reads[source.name]
            if future not in ready:
                if errors is not None:
                    errors[source.name] = "目录仍在加载，本页未包含该来源，请稍后从首页查询"
                continue
            try:
                catalog = future.result()
                if self._registry.get_marketplace(source.name) != source:
                    raise PluginError(f"市场订阅已变更: {source.name}")
            except PluginError as exc:
                if marketplace:
                    raise
                if errors is not None:
                    errors[source.name] = str(exc)
                log(f"市场目录不可用，跳过: {source.name} - {exc}", "WARNING")
            else:
                yield source, catalog

    def search(
        self, query: str = "", marketplace: str = "", *, errors: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> List[Dict[str, object]]:
        """跨市场检索插件条目（名称/描述/分类子串匹配，空串列出全部）。"""
        needle = (query or "").strip().lower()
        records = self._registry.list_installed()
        by_name = {record.name: record for record in records}
        by_source = {(r.source_type, r.source, r.subdir): r for r in records}
        by_repository = {r.source: r for r in records if r.source_type == "git"}
        results: List[Dict[str, object]] = []
        for source, catalog in self._available_catalogs(marketplace, errors, deadline=deadline):
            for entry in catalog.plugins:
                haystack = " ".join([entry.name, entry.description, entry.category]).lower()
                if needle and needle not in haystack:
                    continue
                installed = by_name.get(entry.name)
                if records and installed is None:
                    uri = self.entry_source_uri(entry, source)
                    match = by_source.get((entry.source_type, uri, entry.subdir))
                    if match is None and source.source_type == "github-topic":
                        match = by_repository.get(uri)
                    if match and (not match.marketplace_entry or match.marketplace_entry == entry.name):
                        installed = match
                results.append({
                    **entry.to_dict(),
                    "marketplace": source.name,
                    "installed": installed is not None,
                    "installed_version": installed.version if installed else "",
                })
        return results

    def search_page(
        self, query: str, marketplace: str, offset: int, limit: int | None, *,
        catalog_version: str = "", deadline: float | None = None,
    ) -> dict[str, object]:
        """分页位置只对相同的有序来源和条目有效，部分目录只展示可用首页。"""
        if offset < 0 or (limit is not None and not 1 <= limit <= 100):
            raise PluginError("offset 须为非负整数，limit 须在 1 至 100 之间")
        errors: dict[str, str] = {}
        matches = self.search(query, marketplace, errors=errors, deadline=deadline)
        version = ""
        if not errors:
            # 版本只描述翻页顺序与来源。安装状态变化不应导致偏移量失效。
            keys = [(item["marketplace"], item["name"], item["url"], item["path"], item["subdir"]) for item in matches]
            identity = json.dumps((query.strip().lower(), marketplace, keys), ensure_ascii=False, separators=(",", ":"))
            version = hashlib.sha256(identity.encode()).hexdigest()[:16]
        restart = bool(offset and (errors or (catalog_version and catalog_version != version)))
        end = offset + limit if limit is not None else len(matches)
        page: dict[str, object] = {
            "count": len(matches), "plugins": [] if restart else matches[offset:end],
            "next_offset": end if not restart and not errors and end < len(matches) else None,
            "errors": errors, "catalog_version": version, "restart_required": restart,
        }
        if errors:
            page["hint"] = "目录不完整，数量仅含已加载来源。可指定 marketplace 检索，或稍后从首页重查。"
        elif restart:
            page["hint"] = "目录条目已变动，请从 offset=0 重新查询。"
        return page

    def resolve_entry(self, name: str,
                       marketplace: str) -> Tuple[MarketplacePlugin, MarketplaceSource]:
        """在市场目录中定位插件条目（未指定市场时全市场唯一匹配）。"""
        candidates: List[Tuple[MarketplacePlugin, MarketplaceSource]] = []
        errors: dict[str, str] = {}
        for source, catalog in self._available_catalogs(marketplace, errors):
            entry = catalog.find(name)
            if entry is not None:
                candidates.append((entry, source))
        if errors:
            available = ", ".join(s.name for _, s in candidates)
            hint = f"可用候选来源为 {available}，请指定 marketplace" if available else "请指定 marketplace 或稍后重查"
            raise PluginError(f"市场目录不完整（{', '.join(errors)}），无法核实 '{name}' 的来源。{hint}")
        if not candidates:
            scope = f"市场 '{marketplace}'" if marketplace else "全部已订阅市场"
            raise PluginError(f"{scope}中未找到插件 '{name}'")
        if len(candidates) > 1:
            names = ", ".join(s.name for _, s in candidates)
            raise PluginError(f"插件 '{name}' 在多个市场存在（{names}），请指定 marketplace")
        entry, source = candidates[0]
        if entry.installation == "NOT_AVAILABLE":
            raise PluginError(f"插件 '{name}' 被市场策略标记为不可安装")
        return entry, source

    def entry_source_uri(self, entry: MarketplacePlugin,
                          marketplace: Optional[MarketplaceSource]) -> str:
        """计算条目的绝对来源 URI（写入记录供升级复用）。"""
        if entry.source_type == "git":
            return entry.url
        if marketplace is not None:
            _, base = self._locate_catalog_file(marketplace)
            path = (base / entry.path).resolve()
            if marketplace.source_type != "local" and not path.is_relative_to(base.resolve()):
                raise PluginError(f"市场条目路径越出仓库: {entry.path}")
            return str(path)
        return str(Path(entry.path).expanduser().resolve())

    def _locate_catalog_file(self, source: MarketplaceSource) -> Tuple[Path, Path]:
        """定位市场的 marketplace.json，返回 (文件路径, 条目相对路径解析基准)。

        基准规则：marketplace.json 位于 <root>/.agents/plugins/ 或
        <root>/.claude-plugin/、<root>/.cursor-plugin/ 下时，条目相对路径相对
        <root> 解析；位于市场根时相对其所在目录解析。
        """
        if source.source_type != "local":
            root = marketplace_clone_dir(source.name)
        else:
            root = Path(source.path).expanduser().resolve()
        candidates = (root,) if root.is_file() else (root / rel for rel in _MARKETPLACE_FILE_CANDIDATES)
        for candidate in candidates:
            if candidate.is_file():
                base = candidate.parent
                if candidate.name == "marketplace.json":
                    if base.name == "plugins" and base.parent.name == ".agents":
                        base = base.parent.parent
                    elif base.name in (".claude-plugin", ".cursor-plugin", ".atomcode-plugin"):
                        base = base.parent
                return candidate, base
        raise PluginError(f"市场 '{source.name}' 缺少 marketplace.json: {root}")
