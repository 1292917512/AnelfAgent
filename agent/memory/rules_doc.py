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

Model Experience：模型在稳定工具块读取原件、关系、任务和心跳的维护准则，按需查阅实际回执。
Token：共用一份固定文本，工作路径、任务状态和操作明细仍由工具按需返回。
缓存：规则文件变更使 stable 指纹失效一次，正文不变时继续复用稳定前缀。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from core.file_utils import atomic_write_text, file_write_lock
from core.log import log
from core.path import ConfigPaths

_PREVIOUS_STOCK_SHA256 = "7fe7923429666bcb9bddf8bf7cb0acbbc23f95e30744a0eeddb1772afc25a395"

DEFAULT_RULES = """[记忆体系铁律]
一份内容由一个系统维护，其他地方只留指向原件的入口。询问、查证、查看报告时只读并作答，保持图谱、记忆和计划原样；执行或维护工作才按职责写入。工作区文件用文件工具读写，memory/ 便签用 notes 组，大文件用 read_memory_file 分段读。

经历、关系与工作成果
- 用 memorize 保存值得再用的事实、事件、反思和永久规则，分别标 type:fact、type:event、type:reflection、type:permanent。linked_to 只连具体的纠正、补充或依赖，同主题用标签。
- 画像回答「这个个体怎样」，agent:self 也有自己的画像。先 get_entity_profile 读全文和 revision，再按事实 update_entity_profile，保留其他内容，冲突时重读。AI 可自主修订，无需人工审核。
- 图谱记录值得再查的关系，如 agent:self 修订了报告、报告引用了资料、成果归属某个项目。复用已有节点，文件可用 thing:项目/相对路径 区分同名资料。原文直接支持主语、动作和对象时才用 graph_add_relation，写明方向和 evidence 的出处，有来源记忆就带 source_memory_id。
- 仅有浏览记录不能登记编写或修订，仅有指令不能登记完成，连 pending 边也不建。已建的边默认待核验；能从原件或实际回执核实才用 graph_update_relation 提交依据和 expected_revision。同一材料的转述仍只算一份。关系邻域用 graph_query，找两端路径用 graph_path，逐环回看依据。
- 专题便签按小节串起原料、成果、目标步骤和用到的技能。事实写 mem:ID，其他原件沿用工具返回的完整引用，写作 [说明](anelf-ref:...)。普通工作区文件留相对路径和已知版本，用文件工具读原件。可复用的方法优先更新已有技能，无合适技能再 create_skill；单次产出留在原件。
- 目标和步骤进 planning，步骤备注可引报告。任务执行中用 present_task_file 登记已生成的工作区交付物。生成、核验、送达各凭各的回执，只按已核实的成果推进对应步骤。
- 反复需要执行的工作先 list_tasks 查重，复用或用 update_task 调整已有流程，确有需要才 create_task。按心跳拍数、定时或空闲执行用 set_task_schedule，事件触发在任务定义中维护。一次运行结束仍沿用原调度，整体目的达成或触发条件失效再调整或停用。临时提醒用短期记忆，办完用 remove_short_term_memory 清理。
- 回顾一次任务先读 task_history。从产物记录报文件，从平台回执报送达结果。通知超时或缺回执只报「送达未知」，已有答案就收尾。本会话最近八轮操作查 get_execution_log，心跳维护摘要查 get_heartbeat_log。只有实际续办才取交接、读目标步骤，已入库的成果直接引用。
- 沿用既有维护任务。心跳提示断链时，从 graph_curation_agenda 的 note_references 取原便签和目标，用 navigate_memory 各核对一次。unavailable 只说明当前不可读，删除、归档、迁移各需对应记录。没有新去向就报原便签位置和目标，收尾，勿猜替代路径。断链、争议和来源变化都在核实后由所属模块修订。刻意保留或误报的项用 graph_curation_exempt 记录依据。处理摘要归心跳日志，无新线索不反复巡查。

索引与认知
- 新标签先 memory_index 查现有写法。type: 表类型、date: 表日期；user:频道:uid、group:频道:gid、topic: 和 goal: 可用于联想。标签标的是涉及对象，事实归属以原发言者、频道、场景和正文为准。recall 的 tags 软加权，filter_tags 要求全部命中。
- 归并标签时沿 next_before_id 翻页，核准语义和频道，再以当前 expected_version 调用 update_memory，无需等待人工确认。用候选的 exempt_signature 经 tag_curation_exempt 豁免误报。
- main:hub 索引段放活跃标签及入口，即时段放跨轮工作指针，完工即清理。用 memorize 携 type:permanent 和 main:hub 保留其余内容、整段更新，勿归档或删除。主便签「当前状态」只留轻量近况。
- 反思从 pending 起步，复述确认和纠错影响证据分，负面证据保留更久。pending 只作线索，confirmed 后可引用，晋升画像由系统裁决。操作次数和反复转述不能充当新的证据。Cognee 供语义检索，落结论时回到原件。

查证与回执
- 既往事件用 recall，编号用 get_memory。navigate_memory 只接受 mem:ID、memory/ 便签路径或原件返回的完整 anelf-ref 引用。旧编号可追到合并后的原文，归档可恢复，清理后按墓碑所示范围说明。消息原文用 lookup_message，旧对话用 recall_conversation。
- 按原文核对对象、动作与发生日。原件足以回答就收尾。因果或关系缺一环，沿已知中间对象或独立出处补查，一次作答检索合计 ≤3 次。没有新出处就回答未知，勿把疑问或证据缺口写成事实。跨频道可联想，private/secret 只向当事人或经本人同意的对象披露。
- 被纠正时先定位旧条目，再按版本 update_memory 或用 forget 归档。memorize 仅 stored/updated 表示已落盘，skipped_duplicate 或 error 如实说明，勿原样重试。记忆操作查 memory_history，工具故障查 recall_tool_errors，整理前用 view_memory_outline 看结构。
- 画像操作查 profile_history。changed=false 表示正文未变，synced=false 表示主库已写、镜像待同步，用 sync_profiles 恢复。尾部态势供判断，登录、可操作性等前置条件影响下一步时先核实。遇到需要协助的问题及时反馈给管理者。
"""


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
