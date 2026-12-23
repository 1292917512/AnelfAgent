"""桌面控件的短期引用。只保留执行器复核所需的身份，控件文本不进入持久化记录。"""

from __future__ import annotations

import secrets
import time
from typing import Any


class ControlTargets:
    """跟随桌面控制器的生命周期，有界、按调用来源核对。"""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, dict[str, Any]]] = {}

    def clear(self) -> None:
        self._items.clear()

    def publish(self, scope: str, rows: list[dict[str, Any]], max_age: int) -> list[dict[str, Any]]:
        expiry = time.time() + max_age
        public: list[dict[str, Any]] = []
        for row in rows:
            ref = secrets.token_urlsafe(12)
            self._items[ref] = (scope, {**row["_target"], "expires": expiry})
            if len(self._items) > 96:
                self._items.pop(next(iter(self._items)))
            public.append({"control_ref": ref, **{k: row[k] for k in ("role", "name", "actions", "focused") if k in row}})
        return public

    def lookup(self, scope: str, ref: str) -> dict[str, Any] | None:
        entry = self._items.get(ref)
        if not entry or scope != entry[0] or time.time() >= entry[1]["expires"]:
            return None
        return entry[1]
