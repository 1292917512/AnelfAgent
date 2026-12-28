"""模型供应商管理，供服务层与实体工具共用。

模型看到按需返回的供应商状态和目录，不接收凭据。
Token 增量限于查询结果，目录查询不生成推理请求。
缓存不受影响，连接状态不进入稳定提示前缀。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.llm.config import DEFAULT_BASE_URLS
from agent.llm.model_router import availability
from agent.llm.providers import DRIVERS, AccountDriver, ProviderError, get_driver
from agent.llm.providers.catalog import CATALOG
from core.network import ProxyMode, async_network_client

if TYPE_CHECKING:
    from agent.llm.llm_client import LLMClient
    from agent.llm.llm_manager import LLMManager


class ProviderControl:
    """管理操作不隐式登录、启用模型或更改优先级。"""

    def __init__(self, manager: LLMManager) -> None:
        self.manager = manager

    def definitions(self) -> list[dict[str, Any]]:
        return [entry.public() for entry in CATALOG.values()]

    @staticmethod
    def availability(client: LLMClient) -> dict[str, Any]:
        return availability(client.config).fields()

    def summary(self, provider_id: str) -> dict[str, Any]:
        """工具只读视图。邮箱、错误原文、令牌和连接标识留在授权边界内。"""
        provider = self.manager.get_provider(provider_id)
        if provider is None:
            raise ValueError("供应商不存在")
        spec = CATALOG[provider.api_type]
        result: dict[str, Any] = {
            "active": provider.active, "auth": "account" if spec.account else "api_key",
        }
        if spec.account:
            result["features"] = list(spec.account.features)
            result["builtin_tools"] = sorted(spec.account.builtin_tools)
            try:
                status = self.account(provider_id).status()
                result["account"] = self.public_status(status)
            except ProviderError:
                result["account"] = {"unavailable": True}
        return result

    @staticmethod
    def public_status(status: dict[str, Any]) -> dict[str, Any]:
        return {k: status[k] for k in ("pending", "signed_in", "authorized", "paused", "until")
                if k in status}

    async def operate(self, pid: str, action: str) -> dict[str, Any]:
        provider = self.manager.get_provider(pid)
        if not provider:
            raise ValueError("供应商不存在")
        if provider.api_type in DRIVERS:
            try:
                status = await self.account_action(pid, action)
            except ProviderError as exc:
                # 适配器给出可公开的本机操作提示，网络等外部异常仍隐藏原文。
                raise ValueError(str(exc)) from None
            return {**self.summary(pid), **({"revoked": status["revoked"]} if action == "logout" else {})}
        if action in ("enable", "disable"):
            if not self.manager.update_provider(pid, provider_enabled=action == "enable"):
                raise ValueError("供应商已不存在")
        elif action != "status":
            raise ValueError("此供应商只支持 status、enable、disable")
        return self.summary(pid)

    def account(self, pid: str) -> AccountDriver:
        prov = self.manager.get_provider(pid)
        if not prov or prov.api_type not in DRIVERS:
            raise ValueError("供应商未配置账号登录")
        return get_driver(prov)

    async def account_action(self, pid: str, action: str) -> dict[str, Any]:
        driver = self.account(pid)
        confirmed = True
        if action == "login":
            # 拷贝过来的配置可能仍带启用位，本机尚无授权时先恢复显式启用流程。
            provider = self.manager.get_provider(pid)
            if provider and provider.active and not driver.status()["authorized"]:
                self.manager.update_provider(pid, account_enabled=False)
            await driver.login()
        elif action == "cancel":
            await driver.cancel()
        elif action == "logout":
            try:
                self.manager.update_provider(pid, account_enabled=False)
            finally:
                # 配置目录只读时也要撤销会话和清理独立的本机凭据。
                confirmed = await driver.logout()
        elif action == "resume":
            await driver.resume()
        elif action in ("enable", "disable"):
            if action == "enable" and not driver.status()["authorized"]:
                raise ProviderError("请先完成登录并授权使用套餐")
            if not self.manager.update_provider(pid, account_enabled=action == "enable"):
                raise ValueError("供应商已不存在")
        elif action != "status":
            raise ValueError("未知的账号操作")
        return {**driver.status(), "revoked": confirmed}

    @staticmethod
    def model_entries(data: Any) -> List[Dict[str, Any]]:
        """从模型列表响应中提取模型条目。

        兼容 OpenAI 形 {"data": [...]} 与 {"models": [...]}（Gemini 等），
        条目 id 取 id 或 name 字段。
        """
        if not isinstance(data, dict):
            return []
        entries = data.get("data")
        if not isinstance(entries, list):
            entries = data.get("models")
        if not isinstance(entries, list):
            return []
        return [m for m in entries if isinstance(m, dict)]

    async def fetch_remote_models(
        self, base_url: str, api_key: str, api_type: str = "openai",
        proxy_mode: ProxyMode = "system",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> List[Dict[str, Any]]:
        """从供应商 API 拉取远程可用模型列表，自动适配不同 api_type。

        候选路径和翻页规则由连接声明。每次最多读取 50 页。
        """

        from agent.llm.url_utils import models_endpoint_candidates, validate_remote_url

        effective_url = base_url.strip() or DEFAULT_BASE_URLS.get(api_type, "")
        if not effective_url:
            return []
        validate_remote_url(effective_url, bool(api_key))

        definition = CATALOG[api_type]
        headers = definition.headers(api_key, extra_headers)

        candidates = models_endpoint_candidates(effective_url)
        async with async_network_client(timeout=15.0, proxy_mode=proxy_mode) as c:
            r = None
            for url in candidates:
                r = await c.get(url, headers=headers)
                if r.status_code != 404:
                    break
            if r is None:
                return []
            r.raise_for_status()
            data = r.json()
            entries = self.model_entries(data)
            if definition.next_page:
                previous = None
                for _ in range(49):
                    params = definition.next_page(data) if isinstance(data, dict) else None
                    if not params or params == previous:
                        break
                    previous = params
                    r = await c.get(r.url, params=params, headers=headers)
                    r.raise_for_status()
                    data = r.json()
                    entries.extend(self.model_entries(data))

            seen: set = set()
            result: List[Dict[str, Any]] = []
            for m in entries:
                model_id = m.get("id") or m.get("name") or ""
                if not isinstance(model_id, str) or not model_id or model_id in seen:
                    continue
                seen.add(model_id)
                result.append({
                    "id": model_id,
                    "owned_by": m.get("owned_by", m.get("created_by", "")),
                    "created": m.get("created") or m.get("created_at"),
                })
            result.sort(key=lambda x: x["id"])
            return result

    async def fetch_provider_remote_models(
        self, provider_id: str,
    ) -> List[Dict[str, Any]]:
        """通过已配置的供应商凭据拉取远程可用模型列表。"""
        mgr = self.manager
        prov = mgr.get_provider(provider_id)
        if prov is None:
            return []
        if prov.api_type in DRIVERS:
            rows = await get_driver(prov).catalog()
        else:
            rows = await self.fetch_remote_models(prov.base_url, prov.api_key, prov.api_type, prov.proxy_mode)
        if mgr.get_provider(provider_id) is not prov:
            raise ValueError("连接已变化，请重新拉取目录")
        reserved, aliases = mgr.catalog_bindings(provider_id)
        definition = CATALOG[prov.api_type]
        result: list[dict[str, Any]] = []
        for row in rows:
            remote = row["id"]
            local_ids = aliases.get(remote, [])
            local = local_ids[0] if local_ids else definition.suggested_id(provider_id, remote, reserved)
            reserved.add(local)
            result.append({**row, "suggested_id": local, "already_added": bool(local_ids)})
        return result
