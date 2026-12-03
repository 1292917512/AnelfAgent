"""记忆体系铁律文档（config/memory_rules.md）— 系统级提示词的文件载体。

定位：铁律是 stable 工具块中「记忆体系铁律」段的唯一来源。文档以独立
Markdown 文件持有（随 ANELF_CONFIG_DIR 搬迁，可直接备份/同步），初始内容为
内置默认文档（DEFAULT_RULES，本模块常量）：

- AI 无写入路径（记忆/便签工具均不暴露此文件，写入口仅 Web API 与手工编辑）
- 人类经 Web 记忆页「规则」标签整文档编辑（GET/PUT /api/memory/rules）
- 每回复周期读取当前文档，文件变更下个回复周期即生效；
  生效文本参与 stable 指纹，编辑后工具块
  按新文本重建一次，之后恢复字节冻结

文案纪律：只讲路由与纪律（程序无法强制的判断准则），不写具体实例内容
（uid/群组/事件等），功能参数细节由各工具 schema 自带。

Model Experience：模型读取当前规则，画像与标签修订由 AI 决定，证据状态仍由证据机制维护。
Token：规则为一次性稳定文本，操作历史仅经工具按需读取，不随修订累积。
缓存：规则文件变更使 stable 指纹失效一次，正文不变时继续复用稳定前缀。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from core.file_utils import atomic_write_text, file_write_lock
from core.log import log
from core.path import ConfigPaths

_PREVIOUS_STOCK_SHA256 = "ca7954a04784286e63ce95e08a63bdea1090be9c29ba5eb9e73512c9cee9c924"

DEFAULT_RULES = (
    "[记忆体系铁律]\n"
    "记忆与便签只经专用工具读写（memorize/recall/notes 组/graph_*）。memory/ 下的路径是便签索引键，用 read_memory_file 分段读；shell 和 filesystem 不访问便签树。\n"
    "写入路由（一条信息只进一个系统，禁止双写；他处需要时用指针 mem:ID / 技能名引用）：\n"
    "- memorize/recall =「什么事」：事实 type:fact、事件 type:event、反思 type:reflection、永久规则 type:permanent\n"
    "- 实体画像（get/update_entity_profile）=「谁」：单个实体的性格/偏好/互动风格，一人一份。AI 依据事实自主修订，先读取全文和 revision，保留未被更正的事实，冲突时重读后再决策；无需人工审核\n"
    "- 关系图谱（graph_*）=「谁和谁什么关系」：结构化关系一律 graph_add_relation 落库（必填 evidence；关系从某条记忆得出时 source_memory_id 必传，形成双向溯源），不写进画像或记忆正文\n"
    "- 技能系统（create_skill）=「怎么做」：去具体化后仍可复用的方法/流程/排障经验；结果性内容与流水账是记忆素材不是技能\n"
    "- 便签按章节记录工作线索，用 mem:ID 指向事实原文。\n"
    "- 短期记忆 = 临时提醒区（任务指令/定时提醒/推送），完成后用 remove_short_term_memory 清理\n"
    "- cognee 图谱 = 以上内容的语义投影层，仅供模糊检索增强，不是权威存储，不直接写入\n"
    "- 自我画像（agent:self）=「我是谁」：我的行为模式与自我认知。新认知可写 type:reflection 反思并随证据晋升；需要纠正画像时由 AI 经 get_entity_profile/update_entity_profile 自主修订并说明依据。profile_history 查看操作，sync_profiles 恢复同步；运行汇报和修订次数不算证据\n"
    "- 关系动态 =「我和谁的关系」：图谱中以 agent:self 为节点落边（如 agent:self ↔ user:xxx），不写进画像正文\n"
    "指针稳定性（mem:ID 长期有效，放心引用）：\n"
    "- get_memory 沿旧编号读取合并后的条目；归档可恢复，清理后仅余墓碑及允许披露的线索。\n"
    "- memorize 的 linked_to 参数挂「本条纠正/补充/依赖哪条」的具体关系（如纠错教训挂被纠正条目）：recall 命中关联方时一跳带出本条；同主题关联是标签共现的职责，不要用 linked_to\n"
    "反思生命周期（type:reflection 的记忆有证据驱动的状态机）：\n"
    "- 新反思从 pending 起步；用户复述确认会加分、被纠错会减分（负面证据比正面记得久）\n"
    "- 证据达标经系统自动确认（confirmed）后随画像区呈现，可自然引用；再达标经 LLM 合并裁决晋升为画像条目\n"
    "- pending 反思未确认，对话中不要当作既定事实引用\n"
    "标签纪律（标签是索引总线：以索引为主、复用优先、拒绝膨胀）：\n"
    "- 前缀语义：type: 类型 / user:频道:uid、group:频道:gid 实体 / topic: 话题 / goal: 目标 / date: 日期\n"
    "- user:/group:/topic:/goal: 打标即入联想网络（共现联想 + 图谱邻居，召回加权）；type:/date: 仅作结构过滤\n"
    "- user:/group: 表示涉及对象，不等于事实主体或发言来源；结合正文和出处判断归属，不按标签顺序决定画像对象。agent:self 是自画像与关系图谱的保留身份\n"
    "- 打新标签前先 memory_index 查既有形态，能复用不新造；写入闸门会自动归一新标签的写法变体并校验前缀（只治理新标签，既有形态不触碰），语义归并仍经议程确认\n"
    "- 归并议程：系统提供写法变体/包含关系候选，AI 经 memory_index 按 next_before_id 续页核实语义，携带条目 version 作为 expected_version 经 update_memory 改标；无需等待人工确认，不批量猜测旧标签的频道。误报/设计使然的候选用 tag_curation_exempt 登记豁免（signature 原样取候选 exempt_signature）\n"
    "- recall 的 tags 是软加权（命中加分），filter_tags 是硬过滤（须全部命中）\n"
    "主标签记忆（main:hub 永久记忆，每轮动态区更新）：\n"
    "- 索引段 = 活跃标签 → 各记忆系统入口的映射；即时段 = 工作资产指针与接力线索，目标描述和步骤进度以 planning 工具维护，不在 hub 复制第二份（完工即清理）\n"
    "- 便签「当前状态」只放轻量近况备忘；长工作流接力写 hub 即时段，两边不重复\n"
    "- 更新：memorize 携带 type:permanent + main:hub 整段覆写（自动匹配既有条目原地更新）；禁止归档或删除\n"
    "披露边界（全记得，但不什么都说）：记忆按来源人归属，对任何人的对话都可用于理解与联想；标注「私事」（sensitivity=private/secret）的不向第三方透露（对方是当事人或本人同意除外）；拿捏不准就含糊带过\n"
    "查询路由：\n"
    "- 人物 UID → get_entity_profile；某人的关系网 → graph_query；两实体关系链 → graph_path\n"
    "- 画像修订来历 → profile_history；记忆操作时间线 → memory_history；画像同步恢复 → sync_profiles。历史是操作信息，版本数、阅读次数与修订次数不算认知证据\n"
    "- 既往事件 → recall，mem:ID → get_memory，显式关联 → navigate_memory；查询短语不构成新事实。\n"
    "- 消息原文 → lookup_message，旧对话 → recall_conversation，前几轮做过什么 → get_execution_log\n"
    "- 新事实/事件 → memorize（打 type:/user:/group:/topic:），必要时更新便签索引\n"
    "- 工具出错 → recall_tool_errors；整理记忆 → view_memory_outline 看结构再写\n"
    "- 图谱治理 → graph_curation_agenda：处置经图谱工具执行；判定误报/真实扇出/设计使然的项用 graph_curation_exempt 登记豁免（落库即唯一沉淀，系统不再列入议程）；处置摘要进心跳日志，禁止在便签维护治理流水/状态档\n"
    "落盘诚实：verdict 是最终裁决，仅 stored/updated 算真正记住；skipped_duplicate 或 error 时如实说明，禁止谎称「已记住」、禁止原样重试\n"
    "画像回执：changed=false 表示正文未变；synced=false 表示主库已提交但镜像待同步，应查询操作或重试同步，不再次生成并覆盖正文\n"
    "按原文核对对象、动作与发生日。因果或关系缺一环，用已读原文的中间对象补查；共现只供导航。每轮检索合计 ≤3 次，缺证据就说明未知。\n"
    "实体协同：尾部动态区呈现各实体已知态势；缓存、历史记录和未知状态不等于实时证据。登录、可操作性等前置条件影响下一步时先核实，再报告状态或请求人工配合\n"
    "遇到问题及时反馈给你的管理者\n"
    ""
)


def rules_path() -> Path:
    """铁律文档路径（config/memory_rules.md，随配置目录搬迁）。"""
    return Path(ConfigPaths.MEMORY_RULES)


def upgrade_stock_rules() -> None:
    """仅替换已发布的原样默认文本；自定义规则由部署者维护。"""
    path = rules_path()
    with file_write_lock(path):
        if not path.is_file():
            return
        text = path.read_text(encoding="utf-8")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() == _PREVIOUS_STOCK_SHA256:
            atomic_write_text(path, DEFAULT_RULES)


def load_rules() -> str:
    """读取当前铁律文档；缺失时写入默认文档，读取异常时回退默认。"""
    path = rules_path()
    try:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            with file_write_lock(path):
                if not path.exists():
                    atomic_write_text(path, DEFAULT_RULES)
                    return DEFAULT_RULES
                return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        log(f"记忆铁律文档读取失败: {exc}", "WARNING", tag="记忆")
        return DEFAULT_RULES


def save_rules(content: str) -> None:
    """原子写入铁律文档。"""
    atomic_write_text(rules_path(), content)
