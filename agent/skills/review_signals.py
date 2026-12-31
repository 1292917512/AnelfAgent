"""按当前回复的已完成操作筛选后台评审材料，是否可复用由模型判断。

模型可见：门槛只影响是否启动技能评审，不向主对话追加提示。
Token 影响：无有效材料时不发起预判、候选检索或完整评审。
缓存影响：仅消费 after_reply 的结构化事实，不改动对话前缀。
"""
from __future__ import annotations

from collections.abc import Sequence

from agent.channel.delivery import is_delivery_tool
from agent.memory.access import MEMORY_GROUPS
from core.entity import EntityRegistry

SKILL_WRITES = ("create_skill", "update_skill", "merge_skills")
_SUPPORT_GROUPS = MEMORY_GROUPS.union({"thinking", "output", "planning", "skills"})
_CONTROL_TOOLS = frozenset({
    "end_reply", "present_plan", "update_goal", "check_background_tasks", "list_entity_methods",
    "activate_tool_group", "deactivate_tool_group", "get_skill",
})


def _task_operation(name: str) -> bool:
    """按工具归属排除控制、投递和内部整理，未注册的扩展工具仍可提供经验。"""
    if name in _CONTROL_TOOLS or is_delivery_tool(name):
        return False
    entity = EntityRegistry.get(name)
    return entity is None or entity.group not in _SUPPORT_GROUPS


def has_review_material(operations: Sequence[object], minimum: int) -> bool:
    """按成功批次计数，同一工具跨批次失败后成功可提前评审。已沉淀的经历不重复计数。"""
    if minimum <= 0:
        return True
    completed: set[int] = set()
    failed: dict[str, int] = {}
    recovered = False
    saved_batch = 0
    for position, item in enumerate(operations, start=1):
        if not isinstance(item, dict):
            continue
        name, success = item.get("name"), item.get("success")
        if not isinstance(name, str) or not name or not isinstance(success, bool):
            continue
        if item.get("status") not in (None, "ok", "error"):
            continue
        batch = item.get("batch", position)
        if not isinstance(batch, int) or batch <= saved_batch:
            continue
        if name in SKILL_WRITES:
            if success and item.get("written") is not False:
                saved_batch = batch
                completed.clear()
                failed.clear()
                recovered = False
            continue
        if not _task_operation(name):
            continue
        if not success:
            failed.setdefault(name, batch)
        else:
            completed.add(batch)
            if name in failed and failed[name] < batch:
                recovered = True
    return recovered or len(completed) >= minimum
