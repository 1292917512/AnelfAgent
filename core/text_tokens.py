"""文本预算使用同一份本地分词资源，冷启动失败只短时降级。

模型看到的仍是原文，包括形似特殊标记的普通文本。
Token 影响由使用方的窗口和裁剪规则决定，不产生模型请求。
这里只缓存成功加载的分词器，不存储正文或模型前缀。
"""

from __future__ import annotations

import os
import time
from importlib.util import find_spec
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING

from core.log import log

if TYPE_CHECKING:
    from tiktoken import Encoding

# tiktoken 按词表资源地址的摘要命名本地缓存，LiteLLM 随包提供同名文件。
_CL100K_FILE = "9b5ad71b2ce5302211f9c61530b329a4922fc6a4"
_lock = Lock()
_encoding: Encoding | None = None
_failed_dir: str | None = None
_retry_after = 0.0


def _cache_dir() -> str:
    """尊重显式路径。在 LiteLLM 初始化前也能使用它随包分发的本地词表。"""
    if "TIKTOKEN_CACHE_DIR" in os.environ:
        return os.environ["TIKTOKEN_CACHE_DIR"]
    configured = os.getenv("CUSTOM_TIKTOKEN_CACHE_DIR") or os.getenv("DATA_GYM_CACHE_DIR")
    if not configured:
        spec = find_spec("litellm")
        if spec and spec.origin:
            bundled = Path(spec.origin).parent / "litellm_core_utils" / "tokenizers"
            if bundled.is_dir():
                configured = str(bundled)
    return os.environ.setdefault("TIKTOKEN_CACHE_DIR", configured) if configured else ""


def get_encoding() -> Encoding | None:
    """加载成功后直接复用。失败后限频重试，资源路径变化时立即重试。"""
    global _encoding, _failed_dir, _retry_after
    cached = _encoding
    if cached is not None:
        return cached
    with _lock:
        if _encoding is not None:
            return _encoding
        source = os.getenv("TIKTOKEN_CACHE_DIR", "")
        try:
            source = _cache_dir()
            if source == _failed_dir and time.monotonic() < _retry_after:
                return None
            # tiktoken 缺词表时会同步请求远端。热路径只读本地 cl100k_base 缓存。
            if not source or not (Path(source) / _CL100K_FILE).is_file():
                raise FileNotFoundError("cl100k_base")
            import tiktoken
            _encoding = tiktoken.get_encoding("cl100k_base")
        except Exception as exc:
            _failed_dir, _retry_after = source, time.monotonic() + 30.0
            log(f"本地分词暂不可用，按字节估算: {type(exc).__name__}", "DEBUG", tag="分词")
        return _encoding


def estimate_text_tokens(text: str) -> int:
    """估算一段普通文本，不把用户输入识别成协议控制符。"""
    if not text:
        return 0
    encoder = get_encoding()
    if encoder is not None:
        try:
            return len(encoder.encode_ordinary(text))
        except Exception as exc:
            log(f"分词异常，按字节估算: {type(exc).__name__}", "DEBUG", tag="分词")
    return (len(text.encode("utf-8", errors="surrogatepass")) + 3) // 4
