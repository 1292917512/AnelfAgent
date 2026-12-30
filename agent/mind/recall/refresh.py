"""新增对话驱动的补充回忆，任务与当前回复共同收尾。

模型可见：新增对话对应的少量记忆及技能候选，经已有 provider 尾部提供。
Token：查询只取近期对话，Jev 只看短证据和未见候选；无新增事实零注入。
缓存：不改变稳定前缀、历史或工具链；未更新的补充快照保持字节稳定。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent.context.observation import context_skills
from agent.judgment.evidence import conversation_evidence, dialogue_messages, latest_user_text
from agent.judgment.gate import assess_optional_work
from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.probe import deep_probe_hub
from agent.memory.probe_render import RecallDelta
from agent.memory.recall_fast import has_exact_evidence, search_local
from agent.memory.recall_materials import prepare_materials
from agent.memory.recall_policy import current_recall_policy
from agent.memory.recall_search import prefetch_vector
from agent.memory.scope_tags import boost_scope_matches, scope_tags_from_entity_scopes
from core.config import get_config_bool, get_config_float, get_config_int
from core.hooks import HookMode, hook_execution
from core.log import log
from core.sanitizer import truncate_middle
from core.tags import tag_label

if TYPE_CHECKING:
    from agent.mind.recall.inputs import Recollection


@dataclass(frozen=True, slots=True)
class _DialogueQuery:
    revision: int
    dialogue: list[dict[str, Any]]
    query: str
    focus: str


class DialogueRecollection:
    """每回复一个工作者，只保留最新待查对话；旧结果不能越过对话修订。"""

    def __init__(self, recall: Recollection, scope: str, conversation: list[dict[str, Any]]) -> None:
        self.recall = recall
        self.scope = scope
        self.state = deep_probe_hub.state_for(scope)
        self._visible: dict[int, int] = {}
        self.task: asyncio.Task[None] | None = None
        self._active: asyncio.Task[None] | None = None
        self.pending: _DialogueQuery | None = None
        self.latest_input = latest_user_text(conversation)
        self.count = 0
        self.watermark: tuple[int, int] | None = None
        deep_probe_hub.record(scope, identifiers=(f"skill:{skill['name']}" for skill in context_skills(conversation)))

    def offer(self, conversation: list[dict[str, Any]], *, watermark: tuple[int, int]) -> None:
        """在真实用户消息并入后调用；仅调度内存快照，不等待检索。"""
        state = self.state
        if state is None or deep_probe_hub.state_for(self.scope) is not state or self.recall.retriever is None:
            return
        if watermark == self.watermark:
            return
        self.watermark = watermark
        latest_input = latest_user_text(conversation)
        if latest_input == self.latest_input:
            return
        # 回到先前的话题或只更正标识符大小写时，同样要让在途结果失效。
        self.latest_input = latest_input
        state.revision += 1
        self.pending = None
        if self._active is not None and not self._active.cancelling():
            self._active.cancel()
        policy = current_recall_policy(self.scope)
        if (not latest_input or not policy.background or policy.tags or policy.level not in {"fast", "deep"}
                or not get_config_bool("memory_probe_inject", True)
                or not get_config_bool("memory_probe_enabled", True)):
            return
        if self.count >= max(0, min(10, get_config_int("memory_dialogue_refresh_limit", 3))):
            return
        dialogue = [message for message in dialogue_messages(conversation) if message["role"] == "user"
                    or (message.get("_source") or {}).get("origin") == "conversation"
                    or message.get("_layer") == "conversation"][-6:]
        latest = next((index for index in range(len(dialogue) - 1, -1, -1) if dialogue[index]["role"] == "user"), None)
        if latest is None:
            return
        focus = MemoryRetriever._extract_focus_query([dialogue[latest]], max_chars=600)
        if not focus:
            return
        context = MemoryRetriever._extract_query(dialogue[:latest], max_chars=180)
        query = f"{focus}\n{context}" if context and context not in focus else focus
        self.pending = _DialogueQuery(state.revision, dialogue, query, focus)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._work(), name=f"memory.dialogue.{self.scope}")
            state.task = self.task

    def acknowledge(self, messages: list[dict], providers: list[dict]) -> None:
        """仅依据同一回复最终装配的正文确认可见事实。"""
        if self.state is None or deep_probe_hub.state_for(self.scope) is not self.state:
            return
        for message in providers:
            if message.get("_source", {}).get("provider") == "memory_deep_probe":
                deep_probe_hub.acknowledge(self.scope, message["content"])
        self._visible.update(deep_probe_hub.acknowledge_base(self.scope, messages))

    def stop(self) -> None:
        """只撤销本轮仍在运行的增量召回。"""
        self.pending = None
        if self.state is not None and deep_probe_hub.state_for(self.scope) is self.state:
            deep_probe_hub.stop(self.scope)

    async def close(self) -> None:
        """回复结束即取消并回收工作者，不为迟到回忆另起模型调用。"""
        self.stop()
        if self.task is not None:
            if not self.task.cancelling():
                self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        # 同一回复内多个工具轮次只确认一次。统计写入不阻塞首轮模型请求。
        visible, self._visible = self._visible, {}
        if visible and self.recall.memory_store is not None:
            await self.recall.memory_store.record_exposure(visible)

    def _current(self, revision: int) -> bool:
        return (self.state is not None and deep_probe_hub.state_for(self.scope) is self.state
                and self.state.revision == revision)

    async def _work(self) -> None:
        while self.pending is not None:
            request, self.pending = self.pending, None
            if not self._current(request.revision):
                return
            self.count += 1
            self._active = asyncio.create_task(self._refresh(request), name="memory.dialogue.refresh")
            try:
                await self._active
            except asyncio.CancelledError:
                owner = asyncio.current_task()
                if owner is not None and owner.cancelling():
                    raise
            finally:
                self._active = None

    async def _refresh(self, request: _DialogueQuery) -> None:
        """当前修订同时拥有检索和判断。完成取消清理后工作者才处理下一次输入。"""
        revision = request.revision
        async with hook_execution("memory.dialogue", "context_refresh", HookMode.ASYNC, scope=self.scope) as run:
            try:
                budget = max(0.1, get_config_float("memory_dialogue_refresh_timeout", 5))
                deadline = asyncio.get_running_loop().time() + budget
                async with asyncio.timeout_at(deadline):
                    run.phase, run.operation = "retrieval", "根据新增对话并行检索本地记忆与技能"
                    await run.publish()
                    candidates = await self._candidates(
                        request.query, focus=request.focus, deadline=deadline - budget * 0.25,
                    )
                    if not self._current(revision):
                        run.status, run.detail = "skipped", "对话已更新，未采用旧线索结果"
                        return
                    candidates = deep_probe_hub.unseen(self.scope, candidates)
                    if not candidates:
                        run.detail = "没有需要补充的新事实"
                        return
                    decision = await assess_optional_work(
                        "新增对话的补充回忆",
                        "判断这批候选是否直接帮助理解最新用户消息，或提供当前明确需要的方法。"
                        "仅主题相似、重复已知事实、旧状态冲突或身份不符均不应补充。"
                        "技能候选仅表示可阅读的方法，不代表已经执行；不能因为信息少就默认有用。",
                        {"scope": self.scope, "conversation": conversation_evidence(request.dialogue, max_chars=1400)},
                        candidates=[truncate_middle(delta.text, 400) for delta in candidates],
                    )
                    if self._current(revision) and decision.run:
                        if decision.selected is not None:
                            candidates = [candidates[index] for index in decision.selected]
                        added = deep_probe_hub.publish(self.scope, revision, candidates)
                        run.detail = f"已准备 {added} 项补充资料；下次模型调用按上下文预算读取" if added else "补充快照预算已满或候选已覆盖，未增加内容"
                    else:
                        run.detail = decision.reason if self._current(revision) else "对话已更新，未采用旧线索结果"
            except TimeoutError:
                run.status, run.detail = "skipped", "补充召回预算已用尽，主流程继续；主动召回不受影响"
            except Exception as exc:
                run.status, run.detail = "error", f"{type(exc).__name__}: {exc}"
                log(f"对话补充召回失败: {type(exc).__name__}: {exc}", "DEBUG", tag="记忆")
    async def _candidates(self, query: str, *, deadline: float, focus: str = "") -> list[RecallDelta]:
        """复用现有检索和技能匹配，只返回短候选，不做规划或多级深探。"""
        retriever = self.recall.retriever
        if retriever is None:
            return []

        async def memory() -> list[RecallDelta]:
            results = await search_local(
                retriever, query, deadline=deadline, query_vec_task=vector_task, focus=focus,
            )
            owner_tags = scope_tags_from_entity_scopes([self.scope])
            results = [result for result in results if result.sensitivity == "normal" or owner_tags.intersection(result.tags)]
            results = boost_scope_matches(results, owner_tags)[:3]
            results = await prepare_materials(retriever._store, results, self.scope, deadline=deadline)
            return await deep_probe_hub._memory_deltas(results, retriever._store, "补充记忆")

        async def skills() -> list[RecallDelta]:
            if not get_config_bool("skills_enabled", True):
                return []
            matches = await self.recall.skills.matcher.match(
                [query], top_k=2, deadline=deadline, query_vec_task=skill_vector,
            )
            deltas = []
            from agent.skills.dependencies import mcp_binding_notice
            for matched_skill, _score in matches:
                skill = self.recall.skills.store.get(matched_skill.name)
                if skill is None:
                    continue
                text = (f"{tag_label('skill', skill.name)} {skill.description[:160]}"
                        f"（{skill.state.value}；需要时 get_skill 读取，候选不代表执行）")
                notice = mcp_binding_notice(skill, self.scope)
                if notice:
                    text += f"\n{notice}"
                deltas.append(RecallDelta("相关技能候选", text, f"skill:{skill.name}", text))
            return deltas

        async with prefetch_vector(self.recall.embedder, query, deadline=deadline,
                                   enabled=retriever._store.can_search_vectors) as vector_task:
            # 技能只持有自己的等待句柄。停止等待后匹配器仍可按关键词打分。
            skill_vector = asyncio.shield(vector_task) if vector_task is not None else None
            primary = asyncio.create_task(memory(), name="memory.dialogue.lookup")
            branches = (primary, asyncio.create_task(skills(), name="memory.dialogue.skills"))
            loop = asyncio.get_running_loop()
            try:
                ready, pending = await asyncio.wait(
                    branches, timeout=max(0.0, deadline - loop.time()), return_when=asyncio.FIRST_COMPLETED,
                )
                if pending:
                    remaining = max(0.0, deadline - loop.time())
                    if primary in ready and not primary.cancelled() and primary.exception() is None:
                        unseen = deep_probe_hub.unseen(self.scope, primary.result())
                        if has_exact_evidence(focus or query, (delta.text for delta in unseen)):
                            if skill_vector is not None and not skill_vector.done():
                                skill_vector.cancel()
                            remaining = min(remaining, 0.06)
                    completed, _ = await asyncio.wait(pending, timeout=remaining)
                    ready.update(completed)
            finally:
                for branch in branches:
                    if not branch.done():
                        branch.cancel()
                await asyncio.gather(*branches, return_exceptions=True)
        deltas: list[RecallDelta] = []
        for branch in branches:
            if branch not in ready or branch.cancelled():
                continue
            if (error := branch.exception()) is not None:
                log(f"补充召回分支失败: {type(error).__name__}", "DEBUG", tag="记忆")
            else:
                deltas.extend(branch.result())
        return deltas
