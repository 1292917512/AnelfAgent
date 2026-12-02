"""System One 服务商的能力筛选和请求编码。

模型看到：文本题沿用原有 state；视觉题同时收到有序的共享原图。
Token：每张共享图片在状态中出现一次，多题复用同批输入。
缓存：图片引用与传输数据只在本次判断中存在，不进入主模型前缀。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from agent.judgment.images import MIB, ImageLoader, is_remote
from agent.judgment.types import (
    BoxQuestion,
    IncompatibleRequest,
    JsonValue,
    JudgmentError,
    JudgmentProtocol,
    Question,
    ScoreQuestion,
    question_payload,
)
from core.tool_errors import ErrorCause

FilePart = tuple[str, tuple[str | None, bytes, str]]


@dataclass
class JudgmentRequest:
    state: JsonValue
    questions: dict[str, Question]
    images: tuple[str, ...] = ()
    _loader: ImageLoader = field(default_factory=ImageLoader, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.questions or not isinstance(self.state, (str, dict, list)):
            raise JudgmentError("需要非空问题表，state 须为文本、对象或数组", cause=ErrorCause.PARAM, retryable=False)
        if any(not isinstance(src, str) or not src.strip() for src in self.images):
            raise JudgmentError("图片来源须为非空路径、HTTP(S) URL 或 Data URL", cause=ErrorCause.PARAM, retryable=False)
        if not self.images and self.has_box:
            raise JudgmentError("Box 定位需要图片", cause=ErrorCause.PARAM, retryable=False)

    @property
    def has_box(self) -> bool:
        return any(isinstance(q, BoxQuestion) for q in self.questions.values())

    def require_support(self, protocol: JudgmentProtocol, *, vision: bool, box: bool) -> None:
        if self.images and not vision:
            raise IncompatibleRequest("此模型未启用图片判断")
        if self.has_box and (not box or protocol != "typesafe"):
            raise IncompatibleRequest("此模型不支持 Box 定位")
        if protocol == "aliyun":
            if len(self.questions) > 16:
                raise IncompatibleRequest("阿里每次最多 16 题")
            if len(self.images) > 4:
                raise IncompatibleRequest("阿里每题最多 4 张图片；共享图片会提供给每道题")
        lo, hi = (2, 255) if protocol == "aliyun" else (1, 10)
        for q in self.questions.values():
            if isinstance(q, ScoreQuestion) and not lo <= len(q.criteria) <= hi:
                raise IncompatibleRequest(f"{protocol} 的 Score 需要 {lo}–{hi} 个等级")
            if protocol == "aliyun" and q.instructions is not None and not isinstance(q.instructions, str):
                raise IncompatibleRequest("阿里的 instructions 需要文本")

    async def encode(self, model: str, protocol: JudgmentProtocol) -> tuple[dict[str, Any], list[FilePart]]:
        payload: dict[str, Any] = {"state": self.state, "model": model,
                                   "questions": {qid: question_payload(q) for qid, q in self.questions.items()}}
        if not self.images:
            return payload, []
        has_state = bool(self.state.strip() if isinstance(self.state, str) else self.state)
        if protocol == "aliyun":
            if not has_state:
                payload["state"] = "Inspect the supplied images in order."
            urls = [{"url": src if is_remote(src) else (await self._loader.load(src)).data_url()}
                    for src in self.images]
            if len(urls) == 1:
                payload["image"] = urls[0]
            else:
                payload["images"] = urls
            return payload, []

        assets = {}
        refs: dict[str, str] = {}
        files: list[FilePart] = []
        size = 0
        for src in self.images:
            image = await self._loader.load(src, jev=True)
            size += len(image.data)
            if size > 32 * MIB:
                raise IncompatibleRequest("Jev 展开后的图片超过 32 MiB")
            if src not in refs:
                ref = refs[src] = uuid4().hex
                assets[ref] = {"type": "image", "part": ref}
                files.append((ref, (ref, image.data, image.mime)))
        state = self.state if isinstance(self.state, dict) and "images" not in self.state else {"state": self.state}
        payload["state"] = {**(state if has_state else {}), "images": [refs[src] for src in self.images]}
        payload["assets"] = assets
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        if size + len(body) > 32 * MIB:
            raise IncompatibleRequest("Jev 图文请求超过 32 MiB")
        files.insert(0, ("request", (None, body, "application/json")))
        return payload, files
