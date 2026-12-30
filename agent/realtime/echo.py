"""级联通话的文本回声比对，只使用已经开始下行的口播句。

模型看到按键发言、用户改口和无法确认的相似转写，确定的回声不入会话。
Token 仅随保留的真实发言增加，不发起额外的模型调用。
缓存只追加用户发言，音频、比对窗口与口播稿不进入稳定前缀。
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections import deque
from typing import NamedTuple

from core.config import get_config_bool, get_config_float


class SpokenSentence(NamedTuple):
    timestamp: float
    text: str
    unit: int


SpokenHistory = deque[SpokenSentence]
# 小数点、正负号和时间分隔符影响数值，不能作为普通标点抹去。
_BREAKS = re.compile(r"(?:(?![.+:−-]\d)[\W_])+")
_REPEATS = re.compile(r"([^\W\d_])\1+")


def _normalize(text: str) -> str:
    """保留停顿位置，短应答不能只凭句中几个相同的字判成回声。"""
    return _BREAKS.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()


def note_spoken(recent: SpokenHistory, text: str, *, unit: int = 0) -> None:
    """每句的首帧发送成功后记一次，丢弃超过最大回溯窗口的记录。"""
    spoken = _normalize(text)
    if spoken:
        now = time.monotonic()
        while recent and now - recent[0].timestamp > 180.0:
            recent.popleft()
        recent.append(SpokenSentence(now, spoken, unit))


def _matches(probe: str, sentence: str) -> bool:
    spoken = sentence.replace(" ", "")
    if probe == spoken:
        return True
    if len(probe) < 6:
        return sentence.startswith(probe + " ")
    # 去掉一两个字就能把否定句、时间或对象改成另一句话，保留这种首尾差异。
    return len(spoken) - len(probe) > 2 and probe in spoken


def _collapse(match: re.Match[str]) -> str:
    return match[0] if match[1].isnumeric() else match[1]


def is_echo(recent: SpokenHistory, transcript: str, *, captured_at: float, push_to_talk: bool,
            short_command: bool = False) -> bool:
    """按录音结束时间核对。有新增或替换内容时保留原话，只容忍重复音节。"""
    if push_to_talk or not recent or not get_config_bool("realtime_echo_filter_enabled", True):
        return False
    probe = _normalize(transcript).replace(" ", "")
    if len(probe) < 3 and not short_command:
        return False
    window = get_config_float("realtime_echo_filter_seconds", 45.0)
    threshold = get_config_float("realtime_echo_filter_threshold", 0.8)
    compact = _REPEATS.sub(_collapse, probe)
    allow_repeats = len(probe) > len(compact) >= max(6, len(probe) * threshold)
    units: dict[int, list[str]] = {}
    for timestamp, spoken, unit in reversed(recent):
        if timestamp > captured_at:
            continue
        if captured_at - timestamp > window:
            break
        if _matches(probe, spoken) or (allow_repeats and _matches(compact, spoken)):
            return True
        if unit:
            units.setdefault(unit, []).append(spoken.replace(" ", ""))
    # 一次转写可能合并同一次播报的多句，不跨播报单元拼接。
    return any(len(parts) > 1 and probe == "".join(reversed(parts)) for parts in units.values())
