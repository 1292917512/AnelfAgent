"""协议与供应商共用的工具声明及其回执类型。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BuiltinSpec:
    """协议工具声明与服务端回执的对应关系。只有明确只读的工具允许在终态后降级。"""

    item: str
    read_only: bool = False


BUILTINS = {
    "web_search": BuiltinSpec("web_search_call", read_only=True),
    "web_search_preview": BuiltinSpec("web_search_call", read_only=True),
    "file_search": BuiltinSpec("file_search_call", read_only=True),
    "code_interpreter": BuiltinSpec("code_interpreter_call"),
    "computer_use": BuiltinSpec("computer_call"),
    "computer_use_preview": BuiltinSpec("computer_call"),
    "image_generation": BuiltinSpec("image_generation_call"),
    "mcp": BuiltinSpec("mcp_call"),
    "local_shell": BuiltinSpec("local_shell_call"),
    "shell": BuiltinSpec("shell_call"),
    "apply_patch": BuiltinSpec("apply_patch_call"),
    "web_extractor": BuiltinSpec("web_extractor_call"),
    "t2i_search": BuiltinSpec("t2i_search_call"),
    "i2i_search": BuiltinSpec("i2i_search_call"),
}
BUILTIN_TOOL_TYPES: frozenset[str] = frozenset(BUILTINS)
BUILTIN_ITEMS: frozenset[str] = frozenset(spec.item for spec in BUILTINS.values())
