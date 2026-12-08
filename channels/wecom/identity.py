"""解析官方 whoami 的员工身份。只从授权人段落取值，不把机器人或权限说明当作本人。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .cli import PermissionDenied


@dataclass(frozen=True)
class Member:
    userid: str
    name: str = ""


# whoami 以说明文本分别列出机器人和员工。ID 标签在两段中相同。
_ROLE = re.compile(r"(?m)^[ \t]*(机器人|授权真人用户|授权用户|授权员工|授权成员|授权人)身份[ \t]*[：:][ \t]*")
_FIELD = re.compile(r"(?i)(名字|姓名|名称|ID|user_?id|用户ID|成员ID)[ \t]*[：:][ \t]*(.+)")
_ID_VALUE = re.compile(r"[a-zA-Z0-9_+/=@.:-]{1,512}")
_IDENTIFIER = r"""["'\x60 ]*\s*[:：=]\s*["'\x60 ]*([a-z0-9_+/=@.:-]+)"""
_ID = re.compile(r"(?ai)(?<![\w-])(?:userid|user_id|成员ID|用户ID)" + _IDENTIFIER)
_BOT = re.compile(r"(?ai)(?:机器人|aibot|bot)[\s_-]*(?:user[ _-]?)?id" + _IDENTIFIER)
SELECT_SELF = "无法自动识别本人，请在「选择接收范围」中输入你的企业微信姓名，点击「查找成员」后选择「这是我」"


def _section(text: str) -> Member:
    ids: set[str] = set()
    names: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _FIELD.fullmatch(line.strip())
        if not match:
            break
        key, value = match[1], match[2].strip()
        if key in ("名字", "姓名", "名称"):
            if value and len(value) <= 128:
                names.add(value)
        elif _ID_VALUE.fullmatch(value):
            ids.add(value)
    if len(ids) != 1 or len(names) > 1:
        raise PermissionDenied(SELECT_SELF)
    return Member(ids.pop(), next(iter(names), ""))


def parse(context: str, user_id: str = "") -> Member | None:
    """分段身份优先。旧格式只接受明确的成员标识或经用户指定并与原文核对的 ID。"""
    parts = _ROLE.split(context)
    if len(parts) > 1:
        employees = [text for role, text in zip(parts[1::2], parts[2::2], strict=True) if role != "机器人"]
        if len(employees) != 1:
            raise PermissionDenied(SELECT_SELF)
        member = _section(employees[0])
        if user_id and user_id != member.userid:
            raise PermissionDenied("配置的本人 ID 与授权员工不一致，请重新选择本人")
        return member

    if user_id:
        if not matches_employee(context, user_id):
            raise PermissionDenied("配置的本人 ID 与授权员工不一致，请重新选择本人")
        return Member(user_id)
    ids = set(_ID.findall(context)) - set(_BOT.findall(context))
    if len(ids) == 1:
        return Member(ids.pop())
    return None


def matches_employee(context: str, user_id: str) -> bool:
    """旧格式的手动选择必须精确命中授权信息中的员工 ID。"""
    bot_ids = set(_BOT.findall(context))
    ids = set(_ID.findall(context)) - bot_ids
    if not user_id or user_id in bot_ids or (ids and user_id not in ids):
        return False
    boundary = r"[\w+/=@.-]"
    return bool(re.search(f"(?<!{boundary})" + re.escape(user_id) + f"(?!{boundary})", context, re.ASCII))
