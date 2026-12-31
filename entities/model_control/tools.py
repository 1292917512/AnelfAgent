"""模型控制实体 — 列出/切换/参数调整/优先级控制 + 供应商/模型注册 + 子代理统一注册表 + Ollama 本地模型管理。

AI 通过这些工具可以自主完成：
- 查看所有可用模型及其能力（含运行时学习到的端点限制）
- 热切换当前思考模型（立即生效，同时持久化）
- 临时调整本次回复的模型、思考和速度，管理供应商授权、用量回退与实际调用记录
- 持久化修复模型配置（update_model_config，固化端点行为问题的修复）
- 新增/修改/删除供应商（add_provider/update_provider/remove_provider，连接与密钥信息）
- 注册/删除模型（add_model/remove_model，注册后即可被 switch_model/delegate_task 选用）
- 手改配置文件后主动热重载（reload_model_config；文件监听也会自动触发）
- 查看/修改模型优先级顺序
- 子代理统一注册表增删改查：内置难度档（easy/medium/hard，delegate_task 的
  difficulty 参数是其语法糖）与自定义档案同套 CRUD，候选池有序可含降级链
- 管理 Ollama 本地模型（状态、拉取、删除、详情）— 仅在检测到本地安装 Ollama 时才注册

Model Experience:
- 模型看到：本组工具 schema（静态注册）；按需读取模型详情、更新类型和扩展参数；档案内容不注入任何 prompt 层，
  AI 经 list_sub_agents 按需查询；Ollama 失败回执保留退出码与输出证据
- token 影响：工具 schema 增量（一次性），档案查询按需
- KV Cache 影响：无持续影响 — 无动态内容进入前缀层，档案变更不触碰任何缓存字节
"""

from __future__ import annotations

import json
import math
import re
import shutil
from typing import TYPE_CHECKING, Any

from core.config import expand_env_refs, is_masked_secret, mask_secret
from core.sanitizer import sanitize_text
from entities._sdk import ErrorCause, ProxyMode, entity, error_from_exception, tool, tool_error

if TYPE_CHECKING:
    import subprocess

    from entities._sdk import LLMManager

entity("model_control", "模型控制 - 供应商授权、切换模型、思考速度、用途与回退")

from entities.model_control import controls as _controls  # noqa: E402,F401

# Ollama 工具仅在本地检测到 ollama 命令时才注册，避免无用工具占用资源
_OLLAMA_AVAILABLE = shutil.which("ollama") is not None
if _OLLAMA_AVAILABLE:
    entity("ollama", "本地 Ollama 模型管理 - 状态查询、模型拉取/删除/详情")


# ==================================================================
# 模型控制工具
# ==================================================================


@tool(name="list_models", concurrency_safe=True, group="model_control", tags=["core"],
      description="列出模型、供应商、授权与可用状态，指定 model_name 读取可修改项、思考和加速档位")
def list_models(model_name: str = "") -> str:
    """查看模型摘要或指定模型的配置；供应商密钥不返回明文。

    Args:
        model_name: 模型配置 ID；留空列出摘要，指定后读取该模型的配置供更新前后核对。
    """
    try:
        from entities._sdk import get_llm_manager
        manager = get_llm_manager()

        from entities._sdk import editable_model_settings, get_provider_control
        control = get_provider_control()
        if model_name:
            client = manager.get_client(model_name)
            if client is None:
                return tool_error(f"模型 '{model_name}' 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
            cfg = client.config
            return sanitize_text(json.dumps({
                "model_id": cfg.name, "provider_id": cfg.provider_id,
                "provider": control.summary(cfg.provider_id),
                **client.reply_capabilities(), **control.availability(client),
                "base_url": cfg.base_url, "api_type": cfg.api_type,
                "media_protocol": cfg.effective_media_protocol, "proxy_mode": cfg.proxy_mode,
                "config": editable_model_settings(client),
                "update_tool": "update_model_config",
                "patch_tool": "patch_model_config",
                "single_field_updates": list(_UPDATABLE_FIELDS),
                "structured_values": "model_types/speed_modes/builtin_tools 用 JSON 数组，extra_body/thinking 用对象，整体替换",
            }, ensure_ascii=False))

        summary = manager.get_models_summary()
        priorities = manager.get_type_priorities()
        default_name = manager.default_name

        result: dict = {
            "tool_group": "model_control",
            "current_default": default_name,
            "model_summary": summary,
            "priorities": priorities,
            # 供应商摘要（密钥掩码），供 add_model/update_provider 发现 provider_id
            "providers": [
                {
                    "id": p["id"],
                    "name": p["name"],
                    "base_url": p["base_url"],
                    "api_type": p["api_type"],
                    "media_protocol": p.get("media_protocol", ""),
                    "proxy_mode": p.get("proxy_mode", "system"),
                    "api_key": mask_secret(str(p.get("api_key", ""))),
                    "model_count": p.get("model_count", 0),
                    "model_order": manager.provider_model_ids(p["id"]),
                    **control.summary(p["id"]),
                }
                for p in manager.list_providers()
            ],
        }
        # 运行时学习到的端点限制（仅列出存在问题的模型）
        issues = _collect_runtime_issues(manager)
        if issues:
            result["runtime_issues"] = issues
            result["hint"] = "runtime_issues 为运行时临时自适应（重启失效），可用 update_model_config 固化修复"
        return sanitize_text(json.dumps(result, ensure_ascii=False))
    except Exception as e:
        return error_from_exception(e, action="列出模型")


def _collect_runtime_issues(manager: "LLMManager") -> dict:
    """汇总各模型运行时学习到的端点限制（无问题返回空 dict）。"""
    issues: dict = {}
    for name in manager.get_all_names():
        client = manager.get_client(name)
        if client is None:
            continue
        found = client.get_runtime_issues()
        if found:
            issues[name] = found
    return issues


@tool(name="switch_model", group="model_control", tags=["core"],
      description="修改全局默认模型并持久化。用途和会话固定优先，仅本次切换请用 set_reply_preference")
def switch_model(model_name: str) -> str:
    """热切换默认对话模型，保留已指定的用途和会话模型。

    Args:
        model_name: 要切换到的模型名称（通过 list_models 查看可用名称）
    """
    try:
        from entities._sdk import set_default_model
        ok = set_default_model(model_name)
        if ok:
            return json.dumps({
                "ok": True,
                "message": f"默认模型已切换为 {model_name}，显式用途和会话选择优先",
                "current_model": model_name,
            }, ensure_ascii=False)
        return json.dumps({
            "ok": False,
            "message": f"切换失败：模型 '{model_name}' 不存在、未启用或不支持工具调用，请用 list_models 查看可用列表",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"切换模型 '{model_name}'")


@tool(name="get_current_model", concurrency_safe=True, group="model_control", tags=["core"],
      description="查看当前使用的模型名称、配置参数和会话临时覆盖值")
def get_current_model() -> str:
    """查看当前使用的模型详情，包括名称、底层模型、温度、超时配置和会话临时参数。"""
    try:
        from entities._sdk import (
            control_active_reply,
            get_active_llm_client,
            get_llm_client_class,
            get_llm_manager,
            get_session_llm_params,
        )

        llm = get_active_llm_client()
        manager = get_llm_manager()

        info: dict = {
            "current_model_name": manager.default_name,
            "active_reply": control_active_reply(),
            # 会话级临时参数覆盖：由 set_session_params/clear_session_params 写入、
            # mind 构建 LLM 选项时读取
            "session_params": get_session_llm_params(),
        }

        if isinstance(llm, get_llm_client_class()):
            cfg = llm.config
            info.update(llm.reply_capabilities())
            info.update({
                "model": cfg.model,
                "provider_id": cfg.provider_id,
                "reasoning_effort": cfg.reasoning_effort,
                "reply_reasoning_auto": cfg.reply_reasoning_auto,
                "temperature": cfg.temperature if cfg.temperature is not None else "auto（由模型默认决定）",
                "max_tokens": cfg.max_tokens if cfg.max_tokens else "auto（由模型默认决定）",
                "timeout": cfg.timeout,
                "supports_tools": cfg.supports_tools,
                "supports_vision": cfg.supports_vision,
                "supports_video": cfg.supports_video,
            })
            issues = llm.get_runtime_issues()
            if issues:
                info["runtime_issues"] = issues
                info["hint"] = "runtime_issues 为运行时临时自适应（重启失效），可用 update_model_config 固化修复"

        return json.dumps(info, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取当前模型信息")


@tool(name="set_session_params", group="model_control", tags=["core"],
      description="临时调整当前会话的模型参数（temperature/max_tokens/reasoning_effort），不持久化，重启后恢复。传 -1 表示不修改该参数")
def set_session_params(temperature: float = -1.0, max_tokens: int = -1, reasoning_effort: str = "") -> str:
    """临时覆盖当前会话的模型参数，仅对本次运行有效，不写入配置文件。

    Args:
        temperature: 温度参数 0.0~2.0（传 -1 表示不修改）
        max_tokens: 最大输出 token 数（传 -1 表示不修改）
        reasoning_effort: 仅支持当前模型协约列出的思考档位，空字符串表示不修改
    """
    try:
        from entities._sdk import get_active_llm_client, get_session_llm_params
        client = get_active_llm_client() if reasoning_effort or temperature != -1 else None
        if temperature != -1:
            if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
                return tool_error("温度须在 0~2 之间", cause=ErrorCause.PARAM, retryable=False)
            if client:
                caps = client.temperature_capability
                if caps.state != "unknown" and not caps.accepts(temperature):
                    return tool_error("当前模型不接受该温度", cause=ErrorCause.PARAM, retryable=False)
        if reasoning_effort:
            levels = client.reply_efforts.levels if client else ()
            if reasoning_effort not in levels:
                return tool_error(f"当前模型协约可用档位: {list(levels)}", cause=ErrorCause.PARAM, retryable=False)
        params = get_session_llm_params()

        changed: list[str] = []
        if temperature >= 0:
            params["temperature"] = temperature
            changed.append(f"temperature={temperature}")
        if max_tokens > 0:
            params["max_tokens"] = max_tokens
            changed.append(f"max_tokens={max_tokens}")
        if reasoning_effort:
            params["reasoning_effort"] = reasoning_effort
            changed.append(f"reasoning_effort={reasoning_effort}")

        if not changed:
            return json.dumps({
                "ok": True,
                "message": "未修改任何参数（传 -1 表示保持原值）",
                "current_session_params": params,
            }, ensure_ascii=False)

        return json.dumps({
            "ok": True,
            "changed": changed,
            "current_session_params": params,
            "note": "临时参数，仅本次运行有效，重启后恢复默认",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="设置会话参数")


@tool(name="clear_session_params", group="model_control", tags=["core"],
      description="清除本次会话的临时模型参数，恢复使用模型默认配置")
def clear_session_params() -> str:
    """清除所有临时会话参数，恢复使用模型默认的 temperature 和 max_tokens。"""
    try:
        from entities._sdk import get_session_llm_params
        get_session_llm_params().clear()
        return json.dumps({"ok": True, "message": "已清除所有临时参数，恢复模型默认配置"}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="清除会话参数")


# AI 可持久化修改的模型配置字段（保守白名单：端点行为、能力声明与启用状态类参数，
# 连接/密钥字段 api_key/base_url 等不开放——供应商级变更走 add/update_provider）
_UPDATABLE_FIELDS = {
    "timeout": float,
    "max_tokens": int,
    "context_window": int,
    "supports_forced_tool_choice": bool,
    "supports_reasoning": bool,
    "supports_vision": bool,
    "supports_video": bool,
    "supports_tools": bool,
    "reasoning_effort": str,
    "reply_reasoning_auto": bool,
    "reply_reasoning_auto_rounds": int,
    "reply_speed": str,
    "speed_fallback": bool,
    "speed_modes": list,
    "builtin_tools": list,
    "thinking": dict,
    "chat_protocol": str,
    "enabled": bool,
    "model": str,
    "model_types": list,
    "media_protocol_override": str,
    "extra_body": dict,
}


@tool(name="update_model_config", group="model_control", tags=["core"],
      description="持久化修改模型开关、能力、思考、速度、协议和内置工具。先用 list_models(model_name) 查看可改项与可用档位")
def update_model_config(model_name: str, field: str, value: str, expected_revision: str = "") -> str:
    """持久化修改模型配置并写入配置文件，立即生效。

    Args:
        model_name: 模型名称（通过 list_models 查看）
        field: 配置字段，可选值: timeout（秒）、max_tokens、context_window、
            supports_forced_tool_choice / supports_reasoning / supports_vision /
            supports_video / supports_tools / enabled（布尔）、
            reasoning_effort（reasoning_levels 内的值，空串清除）、reply_reasoning_auto（布尔）、
            reply_reasoning_auto_rounds（轮数）、reply_speed（standard 或 speed_levels 内的值）、
            speed_fallback（明确拒绝加速后允许一次标准重试）、speed_modes（仅已确认支持的自定义网关）、
            builtin_tools（JSON 数组）、thinking（思考协约）、chat_protocol、model（底层模型名）、
            media_protocol_override（协议名、空串自动识别、null 继承供应商）、
            model_types（JSON 字符串数组）、extra_body（JSON 对象，媒体扩展参数默认值）
        value: 新值（按字段类型解析）；数组和对象整体替换，先用 list_models(model_name) 读取，{} 清空扩展参数
        expected_revision: 建议传 list_models(model_name) 返回的 config_revision，版本冲突时重新读取。
    """
    try:
        from entities._sdk import get_llm_manager
        manager = get_llm_manager()

        client = manager.get_client(model_name)
        if client is None:
            return tool_error(f"模型 '{model_name}' 不存在，请用 list_models 查看可用名称",
                              cause=ErrorCause.NOT_FOUND, retryable=False, ok=False)

        if field not in _UPDATABLE_FIELDS:
            return tool_error(f"字段 '{field}' 不允许修改，可修改字段: {list(_UPDATABLE_FIELDS)}",
                              cause=ErrorCause.PARAM, retryable=False, ok=False)

        parsed, parse_err = _parse_field_value(field, value)
        if parse_err:
            return tool_error(parse_err, cause=ErrorCause.PARAM, retryable=False, ok=False)

        from entities._sdk import apply_model_settings, editable_model_settings
        old_value = editable_model_settings(client)[field]
        revision = apply_model_settings(model_name, {field: parsed}, expected_revision)
        if not revision:
            return tool_error(f"更新模型 '{model_name}' 失败，配置写入未生效",
                              cause=ErrorCause.INTERNAL, retryable=False, ok=False)

        return sanitize_text(json.dumps({
            "ok": True,
            "message": f"已持久化 {model_name}.{field}，立即生效且重启后保留",
            "config_revision": revision,
            "model": model_name,
            "field": field,
            "old": old_value,
            "new": editable_model_settings(client)[field],
        }, ensure_ascii=False))
    except Exception as e:
        return error_from_exception(e, action=f"更新模型 '{model_name}' 配置")


def _parse_field_value(field: str, value: str) -> tuple[Any, str]:
    """按字段类型解析配置值，返回 (解析值, 错误描述)。"""
    ptype = _UPDATABLE_FIELDS[field]
    text = value.strip()
    if ptype in (dict, list):
        try:
            structured = json.loads(text)
            json.dumps(structured, allow_nan=False)
        except (ValueError, TypeError):
            return None, f"字段 {field} 需要合法 JSON，数值必须有限"
        if not isinstance(structured, ptype):
            return None, f"字段 {field} 需要 JSON {'对象' if ptype is dict else '数组'}"
        return structured, ""
    if ptype is bool:
        lowered = text.lower()
        if lowered in ("true", "1", "yes"):
            return True, ""
        if lowered in ("false", "0", "no"):
            return False, ""
        return None, f"字段 {field} 需要布尔值（true/false），收到: {value!r}"
    if ptype is str:
        if field == "media_protocol_override":
            return (None if text == "null" else text), ""
        if field == "reasoning_effort":
            from entities._sdk import canonical_efforts
            efforts = canonical_efforts()
            lowered = text.lower()
            if lowered in efforts or not lowered:
                return lowered, ""
            return None, f"字段 {field} 可选值: {sorted(efforts)} 或空串清除，收到: {value!r}"
        # 其余字符串字段（model 等）：任意非空字符串
        if not text:
            return None, f"字段 {field} 需要非空字符串"
        return text, ""
    try:
        parsed = ptype(text)
    except (TypeError, ValueError):
        return None, f"字段 {field} 需要 {ptype.__name__} 类型，收到: {value!r}"
    if not math.isfinite(parsed) or parsed <= 0:
        return None, f"字段 {field} 必须为有限正数，收到: {parsed}"
    return parsed, ""


@tool(name="get_model_priority", concurrency_safe=True, group="model_control", tags=["core"],
      description="查看指定类型（如 chat/vision/embedding/image_gen/image_edit）的模型优先级顺序")
def get_model_priority(model_type: str = "chat") -> str:
    """查看指定模型类型的优先级列表（按优先级从高到低排列）。

    Args:
        model_type: 模型类型，如 chat / vision / embedding / rerank / image_gen / image_edit，默认 chat
    """
    try:
        from entities._sdk import get_llm_manager
        manager = get_llm_manager()
        priorities = manager.get_type_priorities()

        if model_type not in priorities:
            all_types = list(priorities.keys())
            return json.dumps({
                "error": f"未知模型类型 '{model_type}'，可用类型: {all_types}",
            }, ensure_ascii=False)

        return json.dumps({
            "model_type": model_type,
            "priority_order": priorities[model_type],
            "all_priorities": priorities,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取模型优先级")


@tool(name="set_model_priority", group="model_control", tags=["core"],
      description="设置指定模型类型的优先级顺序（逗号分隔的模型 ID 列表），高优先级在前，持久化生效")
def set_model_priority(model_type: str, model_ids: str) -> str:
    """设置指定模型类型的优先级顺序，持久化到配置文件。

    Args:
        model_type: 模型类型，如 chat / vision / embedding / rerank / image_gen / image_edit
        model_ids: 逗号分隔的模型 ID 列表，如 "gpt4o,claude3,qwen" （优先级从高到低）
    """
    try:
        from entities._sdk import get_llm_manager
        id_list = [s.strip() for s in model_ids.split(",") if s.strip()]
        if not id_list:
            return json.dumps({"error": "model_ids 不能为空"}, ensure_ascii=False)

        get_llm_manager().set_type_priority(model_type, id_list)
        return json.dumps({
            "ok": True,
            "model_type": model_type,
            "new_priority": id_list,
            "message": "优先级已更新并持久化",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="设置模型优先级")


# ==================================================================
# 供应商 / 模型注册工具（全生命周期，热生效 + 原子落盘；CRITICAL 走审批面）
# ==================================================================

_ENV_REF_PATTERN = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")


def _resolve_secret_input(value: str) -> tuple[str, bool]:
    """解析密钥入参：完整的 ${ENV_VAR} 引用展开为环境变量值并标记为引用，其余原样返回。"""
    text = value.strip()
    if _ENV_REF_PATTERN.match(text):
        return str(expand_env_refs(text)), True
    return value, False


def _provider_brief(manager: "LLMManager", pid: str) -> dict:
    """供应商脱敏摘要（工具返回用，绝不回显明文密钥）。"""
    prov = manager.get_provider(pid)
    if prov is None:
        return {}
    d = prov.to_dict()
    d["api_key"] = mask_secret(str(d.get("api_key", "")))
    from entities._sdk import get_provider_control
    d.update(get_provider_control().summary(pid))
    d["model_count"] = len(manager.get_provider_models(pid))
    return d


@tool(name="add_provider", group="model_control", tags=["core"], risk="CRITICAL",
      description="新增模型供应商（base_url/api_key/api_type 等连接信息），持久化并立即热生效。"
                  "api_key 支持 ${ENV_VAR} 引用语法（密钥外置到环境变量，配置文件只存引用）")
def add_provider(provider_id: str, base_url: str = "", api_key: str = "", api_type: str = "openai",
                 name: str = "", proxy_mode: ProxyMode = "system", media_protocol: str = "") -> str:
    """新增供应商并持久化，立即生效（无需重启）。

    Args:
        provider_id: 供应商 ID（唯一标识，如 prismml）
        base_url: API 地址，官方账号供应商留空，api_key 也留空，创建后用 provider_action 登录
        api_key: API 密钥；支持 "${ENV_VAR}" 引用（推荐，避免明文落盘）；空 = 无密钥（本地服务）
        api_type: 接口协议类型（非法值会报错并列出可选值）
        name: 显示名（可选，默认同 provider_id）
        proxy_mode: system 跟随全局规则 / direct 直连 / proxy 全局代理
        media_protocol: 媒体协议适配器名（可选，空 = 按 host 自动匹配）
    """
    try:
        from entities._sdk import get_llm_manager, valid_api_types
        manager = get_llm_manager()

        pid = provider_id.strip()
        if not pid:
            return tool_error("provider_id 不能为空", cause=ErrorCause.PARAM, retryable=False)
        if api_type not in valid_api_types():
            return tool_error(f"不支持的 api_type: {api_type!r}，可选值: {valid_api_types()}",
                              cause=ErrorCause.PARAM, retryable=False)

        resolved_key, is_ref = _resolve_secret_input(api_key)
        warnings: list[str] = []
        if is_ref and not resolved_key:
            warnings.append(f"环境变量引用 {api_key.strip()} 当前未设置（展开为空），"
                            "设置该环境变量后重载配置或重启生效")

        if not manager.add_provider(pid, name=name, base_url=base_url, api_key=api_key.strip() if is_ref else api_key,
                                    api_type=api_type, proxy_mode=proxy_mode, media_protocol=media_protocol):
            return tool_error(f"供应商 '{pid}' 已存在，修改连接信息请用 update_provider",
                              cause=ErrorCause.PARAM, retryable=False)

        result: dict = {
            "ok": True,
            "message": f"供应商 '{pid}' 已创建并立即生效",
            "provider": _provider_brief(manager, pid),
            "next": "账号连接请用 provider_action 登录授权，再用 list_provider_models 查询目录并用 add_model 注册模型",
        }
        if warnings:
            result["warnings"] = warnings
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"新增供应商 '{provider_id}'")


@tool(name="update_provider", group="model_control", tags=["core"], risk="CRITICAL",
      description="修改供应商连接信息（换密钥/base_url/协议/代理等），空参数保持不变，"
                  "密钥与地址修改立即传播到该供应商下所有模型，持久化生效")
def update_provider(provider_id: str, base_url: str = "", api_key: str = "", api_type: str = "",
                    name: str = "", proxy_mode: ProxyMode | None = None, media_protocol: str = "",
                    clear_api_key: bool = False) -> str:
    """修改供应商配置并持久化，立即生效。

    Args:
        provider_id: 供应商 ID（list_models 的 providers 列表查看）
        base_url: 新 API 地址（空 = 不变）
        api_key: 新密钥（空或掩码值 = 不变；支持 "${ENV_VAR}" 引用）
        api_type: 新协议类型（空 = 不变）
        name: 新显示名（空 = 不变）
        proxy_mode: system 跟随全局规则 / direct 直连 / proxy 全局代理；省略不变
        media_protocol: 新媒体协议适配器名（空 = 不变）
        clear_api_key: 显式清除原密钥。更换到不同源的地址需提供新密钥或清除旧密钥
    """
    try:
        from entities._sdk import get_llm_manager, valid_api_types
        manager = get_llm_manager()

        pid = provider_id.strip()
        if manager.get_provider(pid) is None:
            return tool_error(f"供应商 '{pid}' 不存在，请用 list_models 查看 providers 列表",
                              cause=ErrorCause.PARAM, retryable=False)
        if api_type and api_type not in valid_api_types():
            return tool_error(f"不支持的 api_type: {api_type!r}，可选值: {valid_api_types()}",
                              cause=ErrorCause.PARAM, retryable=False)

        updates: dict[str, Any] = {}
        for field, value in (("base_url", base_url), ("api_type", api_type), ("name", name),
                             ("proxy_mode", proxy_mode), ("media_protocol", media_protocol)):
            if value:
                updates[field] = value

        warnings: list[str] = []
        if api_key and not is_masked_secret(api_key):
            resolved_key, is_ref = _resolve_secret_input(api_key)
            updates["api_key"] = api_key.strip() if is_ref else resolved_key
            if is_ref and not resolved_key:
                warnings.append(f"环境变量引用 {api_key.strip()} 当前未设置（展开为空）")
        if clear_api_key:
            updates["clear_api_key"] = True
        changed = list(updates)
        if updates:
            try:
                if not manager.update_provider(pid, **updates):
                    return tool_error("供应商已不存在", cause=ErrorCause.STATE, retryable=False)
            except ValueError as exc:
                return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)

        if not changed:
            return json.dumps({
                "ok": True,
                "message": "未修改任何字段（空参数保持不变）",
                "provider": _provider_brief(manager, pid),
            }, ensure_ascii=False)
        result: dict = {
            "ok": True,
            "message": f"供应商 '{pid}' 已更新并立即生效（{', '.join(changed)}）",
            "changed": changed,
            "provider": _provider_brief(manager, pid),
        }
        if warnings:
            result["warnings"] = warnings
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"更新供应商 '{provider_id}'")


@tool(name="remove_provider", group="model_control", tags=["core"], risk="CRITICAL",
      description="删除供应商及其下所有模型（级联删除），持久化并立即生效")
def remove_provider(provider_id: str) -> str:
    """删除供应商并级联删除其下全部模型。

    Args:
        provider_id: 供应商 ID（list_models 的 providers 列表查看）
    """
    try:
        from entities._sdk import get_llm_manager
        manager = get_llm_manager()

        pid = provider_id.strip()
        if manager.get_provider(pid) is None:
            return tool_error(f"供应商 '{pid}' 不存在", cause=ErrorCause.PARAM, retryable=False)
        removed_models = [m["id"] for m in manager.get_provider_models(pid)]
        removed_default = manager.default_name in removed_models
        manager.remove_provider(pid)
        result: dict = {
            "ok": True,
            "message": f"供应商 '{pid}' 及其 {len(removed_models)} 个模型已删除",
            "removed_models": removed_models,
        }
        if removed_default:
            result["note"] = f"原默认模型已随供应商删除，当前默认: {manager.default_name or '(无)'}"
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"删除供应商 '{provider_id}'")


@tool(name="add_model", group="model_control", tags=["core"], risk="CRITICAL",
      description="在指定供应商下注册新模型（能力声明/协议/思考档等），持久化并立即热生效，"
                  "注册后即可被 switch_model / delegate_task / set_model_priority 选用")
def add_model(provider_id: str, model_id: str, model: str = "", model_types: str = "chat",
              supports_tools: bool = True, supports_vision: bool = False,
              supports_video: bool = False, supports_reasoning: bool = False,
              reasoning_effort: str = "", temperature: float = -1.0, max_tokens: int = -1,
              timeout: float = -1.0, context_window: int = 0, chat_protocol: str = "",
              enabled: bool = True, extra_body: dict[str, Any] | None = None,
              thinking: dict[str, Any] | None = None, builtin_tools: list[str] | None = None) -> str:
    """注册新模型到指定供应商下并持久化，立即生效（无需重启）。

    Args:
        provider_id: 目标供应商 ID（list_models 的 providers 列表查看）
        model_id: 模型 ID（系统内唯一标识，如 glm-flash）
        model: 底层 API 模型名（空 = 同 model_id；供应商侧名称与 ID 不同时填写）
        model_types: 模型类型，逗号分隔（chat/vision/embedding/rerank/image_gen/image_edit/asr/tts 等）
        supports_tools: 是否支持工具调用（chat 模型默认 True）
        supports_vision: 是否支持图片理解
        supports_video: 是否支持视频理解
        supports_reasoning: 是否支持思考模式
        reasoning_effort: 默认思考档位（low/medium/high/max，空 = 不主动下发）
        temperature: 采样温度 0~2（传 -1 = 不下发，由端点默认决定）
        max_tokens: 输出预算上限（传 -1 = 不限制）
        timeout: 请求超时秒数（传 -1 = 默认 120）
        context_window: 上下文窗口 token 数（0 = 未知，按 litellm 模型表/默认推断）
        chat_protocol: 对话协议（chat_completions/responses/auto，空 = chat_completions）
        enabled: 是否启用（False = 注册但停用，不参与任何自动选择）
        extra_body: 模型扩展参数默认值（JSON 对象），图片调用 options 可逐项覆盖
        thinking: 思考协约，按 list_provider_models 返回的 settings.thinking 原样填写。
        builtin_tools: 供应商支持的内置工具名称列表。
    """
    try:
        from entities._sdk import canonical_efforts, get_llm_manager
        manager = get_llm_manager()

        pid = provider_id.strip()
        if manager.get_provider(pid) is None:
            provider_ids = [p["id"] for p in manager.list_providers()]
            return tool_error(f"供应商 '{pid}' 不存在（现有: {provider_ids}），先用 add_provider 创建",
                              cause=ErrorCause.PARAM, retryable=False)
        mid = model_id.strip()
        if not mid:
            return tool_error("model_id 不能为空", cause=ErrorCause.PARAM, retryable=False)
        if manager.get_client(mid) is not None:
            return tool_error(f"模型 '{mid}' 已存在，修改参数请用 update_model_config",
                              cause=ErrorCause.PARAM, retryable=False)
        if reasoning_effort and reasoning_effort.lower() not in canonical_efforts():
            return tool_error(
                f"无效的 reasoning_effort: {reasoning_effort!r}，可选值: {sorted(canonical_efforts())}",
                cause=ErrorCause.PARAM, retryable=False)

        kwargs: dict[str, Any] = {
            "model": model.strip() or mid,
            "model_types": [s.strip() for s in model_types.split(",") if s.strip()],
            "supports_tools": supports_tools,
            "supports_vision": supports_vision,
            "supports_video": supports_video,
            "supports_reasoning": supports_reasoning,
            "enabled": enabled,
        }
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort.lower()
        if temperature >= 0:
            kwargs["temperature"] = temperature
        if max_tokens > 0:
            kwargs["max_tokens"] = max_tokens
        if timeout > 0:
            kwargs["timeout"] = timeout
        if context_window > 0:
            kwargs["context_window"] = context_window
        if chat_protocol:
            kwargs["chat_protocol"] = chat_protocol
        if thinking is not None:
            kwargs["thinking"] = thinking
        if builtin_tools is not None:
            kwargs["builtin_tools"] = builtin_tools
        if extra_body is not None:
            json.dumps(extra_body, allow_nan=False)
            kwargs["extra_body"] = extra_body

        try:
            added = manager.add_model(pid, mid, **kwargs)
        except ValueError as exc:
            return tool_error(f"模型参数无效: {exc}", cause=ErrorCause.PARAM, retryable=False)
        if not added:
            return tool_error(f"模型 '{mid}' 已存在或供应商已移除，请重新读取配置",
                              cause=ErrorCause.STATE, retryable=False)

        became_default = manager.default_name == mid
        added_client = manager.get_client(mid)
        result: dict = {
            "ok": True,
            "message": f"模型 '{mid}' 已注册并立即生效",
            "model_id": mid,
            "provider_id": pid,
            "model": kwargs["model"],
            "model_types": kwargs["model_types"],
            "enabled": bool(added_client and added_client.config.enabled),
            "active": bool(added_client and added_client.config.active),
        }
        if added_client and not added_client.config.enabled:
            result["note"] = "模型当前停用，确认需要后用 update_model_config 开启 enabled，并检查供应商总开关"
        elif became_default:
            result["note"] = "当前无默认对话模型，该模型已自动成为默认"
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"注册模型 '{model_id}'")


@tool(name="remove_model", group="model_control", tags=["core"], risk="CRITICAL",
      description="删除指定模型（从配置与优先级列表移除），持久化并立即生效")
def remove_model(model_id: str) -> str:
    """删除模型并持久化。

    Args:
        model_id: 模型 ID（list_models 查看）
    """
    try:
        from entities._sdk import get_llm_manager
        manager = get_llm_manager()

        mid = model_id.strip()
        if manager.get_client(mid) is None:
            return tool_error(f"模型 '{mid}' 不存在，请用 list_models 查看可用名称",
                              cause=ErrorCause.PARAM, retryable=False)
        was_default = manager.default_name == mid
        manager.remove_model(mid)
        result: dict = {"ok": True, "message": f"模型 '{mid}' 已删除"}
        if was_default:
            result["note"] = f"删除的是默认对话模型，当前默认已切换为: {manager.default_name or '(无)'}"
        return json.dumps(result, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"删除模型 '{model_id}'")


@tool(name="reload_model_config", group="model_control", tags=["core"],
      description="手动编辑模型配置文件（llm_clients.json）后立即热重载生效（无需重启），"
                  "返回供应商/模型的增删改摘要；文件监听也会自动触发，本工具提供确定性立即生效路径")
def reload_model_config() -> str:
    """从磁盘重新加载模型配置并 reconcile 应用变更。

    配置不变的模型保持运行时状态（端点学习结果、连接池）；变化的配置原地更新；
    新增/删除即时生效。JSON 语法错误时保留当前运行配置。
    """
    try:
        from entities._sdk import get_llm_manager
        summary = get_llm_manager().reload_from_disk()
        if not summary.get("ok"):
            return tool_error(summary.get("error", "配置重载失败"),
                              cause=ErrorCause.PARAM, retryable=False,
                              hint="修正 llm_clients.json 的 JSON 语法后重试")
        return json.dumps(summary, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="热重载模型配置")


# ==================================================================
# 子代理统一注册表（内置难度档 + 自定义档案，与 Web 管理面同路径，热更新生效）
# ==================================================================


@tool(name="list_sub_agents", group="model_control", tags=["core"],
      description="查看全部子代理档案（名称 → 有序模型候选池 + 执行面）。"
                  "delegate_task 传 agent_name 即可使用对应档案；内置 easy/medium/hard "
                  "即难度三挡（difficulty 1/2/3 的语法糖），可直接指定或调整其模型池。"
                  "自定义档案可携带执行面：instructions 专职守则 / tool_tags 工具选择器 / "
                  "blocked_tools 追加屏蔽 / output_schema 结构化产出契约")
def list_sub_agents() -> str:
    """列出全部子代理档案，供 delegate_task 的 agent_name 参数选用。"""
    try:
        from entities._sdk import get_llm_manager
        profiles = get_llm_manager().list_sub_agents()
        return json.dumps({
            "sub_agents": profiles,
            "usage": "delegate_task(agent_name=档案名) 使用；difficulty 1/2/3 等价于 "
                     "agent_name=easy/medium/hard；内置档可用 update_sub_agent 调整模型池",
            "count": len(profiles),
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查看子代理档案")


@tool(name="create_sub_agent", group="model_control", tags=["core"],
      description="创建自定义子代理档案（名称 + 绑定模型 + 执行面），持久化并热生效。"
                  "创建后 delegate_task(agent_name=名称) 即使用该档案。"
                  "执行面（可选）：instructions 专职守则 / tool_tags 工具选择器 / "
                  "blocked_tools 追加屏蔽 / output_schema 结构化产出契约")
def create_sub_agent(
        name: str,
        model_id: str,
        description: str = "",
        instructions: str = "",
        tool_tags: str = "",
        blocked_tools: str = "",
        output_schema: str = "",
) -> str:
    """创建自定义子代理档案并持久化，立即生效。

    Args:
        name: 档案名（英文字母开头，仅字母/数字/下划线/连字符，≤32 字符，如 researcher；
            easy/medium/hard 为内置难度档保留名，不可创建）
        model_id: 绑定的模型 ID（须为已配置的 chat 模型，通过 list_models 查看）
        description: 用途描述（可选，帮助后续选用）
        instructions: 专职守则（可选，≤4000 字符）：该档案子代理的执行契约——
            做什么/怎么做/红线（如「只读调研，禁止修改任何文件」）
        tool_tags: 工具选择器，逗号分隔（可选，如 "heartbeat,web"；空 = 默认 heartbeat 常态集，
            子代理仍可 activate_tool_group 按需扩展）
        blocked_tools: 追加屏蔽的工具名，逗号分隔（可选，如 "run_shell_command,write_file"）
        output_schema: 输出契约，JSON object 字符串（可选，如 {"summary": "", "facts": []}）；
            子代理最终总结须为该结构的 JSON，父级拿到结构化结果
    """
    try:
        from entities._sdk import get_llm_manager
        ok, message = get_llm_manager().create_sub_agent(
            name, model_id, description,
            instructions=instructions,
            tool_tags=tool_tags or None,
            blocked_tools=blocked_tools or None,
            output_schema=output_schema or None,
        )
        if not ok:
            return tool_error(message, cause=ErrorCause.PARAM, retryable=False)
        return json.dumps({"ok": True, "message": message, "name": name, "model_id": model_id},
                          ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"创建子代理档案 '{name}'")


@tool(name="update_sub_agent", group="model_control", tags=["core"],
      description="更新子代理档案（换绑模型/调整候选池/改描述/改执行面），空参数保持原值，"
                  "持久化并热生效。内置难度档（easy/medium/hard）可经 models 调整其完整模型池"
                  "（池内顺序即优先级，前面的不可用时依次回退），但不收执行面——"
                  "难度语义只是换模型，行为契约归自定义档案")
def update_sub_agent(
        name: str,
        model_id: str = "",
        models: str = "",
        description: str = "",
        instructions: str = "",
        tool_tags: str = "",
        blocked_tools: str = "",
        output_schema: str = "",
) -> str:
    """更新子代理档案并持久化，立即生效。

    Args:
        name: 档案名（通过 list_sub_agents 查看，含内置 easy/medium/hard）
        model_id: 单模型快捷写法（与 models 互斥，后者优先；空 = 不变）
        models: 逗号分隔的完整候选池（如 "glm-flash,qwen-max"），整体替换、
            池内顺序即优先级；空 = 不变（清空池请经 Web 界面）
        description: 新描述（空 = 不变）
        instructions: 新专职守则（空 = 不变；"clear" 清除）
        tool_tags: 新工具选择器，逗号分隔（空 = 不变；"clear" 清除恢复默认）
        blocked_tools: 新增屏蔽工具，逗号分隔（空 = 不变；"clear" 清除）
        output_schema: 新输出契约 JSON object 字符串（空 = 不变；"clear" 清除）
    """
    try:
        from entities._sdk import get_llm_manager
        pool = [s.strip() for s in models.split(",") if s.strip()] if models else None
        tags: Any = None
        blocked: Any = None
        if tool_tags:
            tags = [] if tool_tags == "clear" else tool_tags
        if blocked_tools:
            blocked = [] if blocked_tools == "clear" else blocked_tools
        schema: Any = None
        if output_schema:
            schema = output_schema
        ok, message = get_llm_manager().update_sub_agent(
            name, model_id=model_id, models=pool, description=description or None,
            instructions=instructions or None,
            tool_tags=tags,
            blocked_tools=blocked,
            output_schema=schema,
        )
        if not ok:
            return tool_error(message, cause=ErrorCause.PARAM, retryable=False)
        return json.dumps({"ok": True, "message": message, "name": name}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"更新子代理档案 '{name}'")


@tool(name="delete_sub_agent", group="model_control", tags=["core"],
      description="删除自定义子代理档案，持久化并热生效（内置难度档 easy/medium/hard 受保护不可删除）")
def delete_sub_agent(name: str) -> str:
    """删除自定义子代理档案并持久化。

    Args:
        name: 档案名（通过 list_sub_agents 查看）
    """
    try:
        from entities._sdk import get_llm_manager
        ok, message = get_llm_manager().remove_sub_agent(name)
        if not ok:
            return tool_error(message, cause=ErrorCause.PARAM, retryable=False)
        return json.dumps({"ok": True, "message": message}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action=f"删除子代理档案 '{name}'")


# ==================================================================
# Ollama 本地模型管理工具（从 entities/ollama 迁移）
# ==================================================================


def _get_ollama():
    """获取 OllamaService 实例。"""
    import shutil
    import subprocess
    from dataclasses import dataclass

    from core.log import log

    _DEFAULT_HOST = "http://127.0.0.1:11434"

    @dataclass
    class _OllamaModelInfo:
        name: str
        size: str = ""
        modified: str = ""

    class _OllamaService:
        def __init__(self, host: str = _DEFAULT_HOST) -> None:
            self.host = host.rstrip("/")

        @staticmethod
        def is_installed() -> bool:
            return shutil.which("ollama") is not None

        def is_running(self) -> bool:
            try:
                import httpx
                r = httpx.get(f"{self.host}/api/version", timeout=3.0)
                return r.status_code == 200
            except Exception as e:
                log(f"Ollama 运行状态检测失败: {e}", "DEBUG")
                return False

        def get_version(self) -> str:
            try:
                result = subprocess.run(
                    ["ollama", "--version"], capture_output=True, text=True, timeout=5,
                )
                if result.returncode == 0:
                    return result.stdout.strip()
            except Exception as e:
                log(f"Ollama CLI 版本获取失败: {e}", "DEBUG")
            try:
                import httpx
                r = httpx.get(f"{self.host}/api/version", timeout=3.0)
                if r.status_code == 200:
                    return r.json().get("version", "unknown")
            except Exception as e:
                log(f"Ollama API 版本获取失败: {e}", "DEBUG")
            return ""

        def list_models(self) -> list:
            try:
                import httpx
                r = httpx.get(f"{self.host}/api/tags", timeout=5.0)
                if r.status_code == 200:
                    models = []
                    for m in r.json().get("models", []):
                        size_bytes = m.get("size", 0)
                        size_str = _fmt_size(size_bytes) if size_bytes else ""
                        models.append(_OllamaModelInfo(
                            name=m.get("name", ""),
                            size=size_str,
                            modified=m.get("modified_at", ""),
                        ))
                    return models
            except Exception as e:
                log(f"Ollama API 模型列表获取失败: {e}", "DEBUG")
            # CLI fallback
            try:
                result = subprocess.run(
                    ["ollama", "list"], capture_output=True, text=True, timeout=10,
                )
                if result.returncode == 0:
                    models = []
                    for line in result.stdout.strip().split("\n")[1:]:
                        parts = line.split()
                        if parts:
                            size = parts[2] + " " + parts[3] if len(parts) > 3 else ""
                            models.append(_OllamaModelInfo(
                                name=parts[0],
                                size=size,
                                modified=" ".join(parts[4:]) if len(parts) > 4 else "",
                            ))
                    return models
            except Exception as e:
                log(f"Ollama CLI 模型列表获取失败: {e}", "DEBUG")
            return []

        def pull_model(self, name: str):
            return subprocess.run(
                ["ollama", "pull", name], capture_output=True, text=True, timeout=600,
            )

        def delete_model(self, name: str):
            return subprocess.run(
                ["ollama", "rm", name], capture_output=True, text=True, timeout=30,
            )

        def show_model(self, name: str) -> dict:
            try:
                import httpx
                r = httpx.post(
                    f"{self.host}/api/show", json={"name": name}, timeout=5.0,
                )
                if r.status_code == 200:
                    return r.json()
            except Exception as e:
                log(f"Ollama 模型详情获取失败 ({name}): {e}", "DEBUG")
            return {}

        def get_status(self) -> dict:
            installed = self.is_installed()
            running = self.is_running() if installed else False
            version = self.get_version() if installed else ""
            models = self.list_models() if running else []
            return {
                "installed": installed,
                "running": running,
                "version": version,
                "model_count": len(models),
                "models": [m.name for m in models],
            }

    def _fmt_size(b: float) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} TB"

    return _OllamaService()


def _ollama_command_error(result: subprocess.CompletedProcess[str]) -> str:
    """保留 Ollama 命令的失败证据，避免空 stderr 丢失诊断。"""
    return tool_error(
        (result.stderr.strip() or result.stdout.strip() or f"Ollama 退出码 {result.returncode}")[:300],
        returncode=result.returncode, stdout=result.stdout[-2000:], stderr=result.stderr[-2000:],
    )


if _OLLAMA_AVAILABLE:
    @tool(name="ollama_status", group="ollama",
          description="查询本地 Ollama 服务的运行状态、版本和可用模型列表")
    def ollama_status() -> str:
        """查询本地 Ollama 服务的运行状态、版本和可用模型列表。"""
        try:
            return json.dumps(_get_ollama().get_status(), ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="查询 Ollama 状态")

    @tool(name="ollama_list_models", group="ollama",
          description="列出本地 Ollama 已有的所有模型")
    def ollama_list_models() -> str:
        """列出本地 Ollama 已有的所有模型，包含名称、大小和修改时间。"""
        try:
            models = _get_ollama().list_models()
            return json.dumps({
                "count": len(models),
                "models": [{"name": m.name, "size": m.size, "modified": m.modified} for m in models],
            }, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action="列出 Ollama 模型")

    @tool(name="ollama_pull_model", group="ollama",
          description="拉取（下载）一个 Ollama 模型到本地，操作可能需要较长时间")
    def ollama_pull_model(model_name: str) -> str:
        """拉取（下载）一个 Ollama 模型到本地。

        Args:
            model_name: 要拉取的模型名称，如 llama3、gemma2、qwen2.5
        """
        try:
            result = _get_ollama().pull_model(model_name)
            if result.returncode == 0:
                return json.dumps({"ok": True, "message": f"模型 {model_name} 拉取成功"}, ensure_ascii=False)
            return _ollama_command_error(result)
        except Exception as e:
            return error_from_exception(e, action=f"拉取模型 '{model_name}'")

    @tool(name="ollama_delete_model", group="ollama",
          description="删除本地已下载的 Ollama 模型")
    def ollama_delete_model(model_name: str) -> str:
        """删除本地已下载的 Ollama 模型。

        Args:
            model_name: 要删除的模型名称
        """
        try:
            result = _get_ollama().delete_model(model_name)
            if result.returncode == 0:
                return json.dumps({"ok": True, "message": f"模型 {model_name} 已删除"}, ensure_ascii=False)
            return _ollama_command_error(result)
        except Exception as e:
            return error_from_exception(e, action=f"删除模型 '{model_name}'")

    @tool(name="ollama_model_detail", group="ollama",
          description="查看本地 Ollama 模型的详细信息（参数量、量化级别、架构家族等）")
    def ollama_model_detail(model_name: str) -> str:
        """查看本地 Ollama 模型的详细信息。

        Args:
            model_name: 要查看的模型名称
        """
        try:
            detail = _get_ollama().show_model(model_name)
            if not detail:
                return tool_error(f"无法获取模型 '{model_name}' 的详情",
                                  cause=ErrorCause.NOT_FOUND, retryable=False,
                                  hint="确认模型名称（ollama_list_models 查看）及 Ollama 服务是否运行")
            d = detail.get("details", {})
            return json.dumps({
                "name": model_name,
                "format": d.get("format", ""),
                "parameter_size": d.get("parameter_size", ""),
                "quantization_level": d.get("quantization_level", ""),
                "family": d.get("family", ""),
                "license": (detail.get("license", "") or "")[:200],
            }, ensure_ascii=False)
        except Exception as e:
            return error_from_exception(e, action=f"获取模型 '{model_name}' 详情")
