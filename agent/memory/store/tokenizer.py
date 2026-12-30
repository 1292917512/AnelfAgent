"""FTS 分词器：jieba 词级分词（索引与查询两侧共用同一实现，保证 token 一致）。

背景：unicode61 把连续中文视为单个 token，旧 bigram 查询只能命中标点分隔的
整句子句，中文 FTS 实质失效。本模块将索引与查询统一为 jieba 词级 token：

- 索引侧 `tokenize_for_index`：cut_for_search 细粒度切分（长词与其子词同时
  入索引，兼顾召回率），空格连接后写入 FTS 表；
- 查询侧 `tokenize_for_query`：保留词级输入，再按需补充重叠双字；
- 自定义词典：实体名/图谱节点/高频 topic 标签经 `add_words` 动态注册，
  昵称、梗、专有名词不被切碎。

jieba 导入失败时整体降级为 bigram 切分（与改造前行为一致），降级会显式
记录 WARNING 日志。分词器版本变更（`FTS_TOKENIZER_VERSION`）触发连接层
全量重建 FTS 索引。
"""

from __future__ import annotations

import math
import re
import threading
from types import ModuleType
from typing import Iterable, List

from core.log import log

from .identifiers import symbol_names

# 分词器版本：索引模式/词典策略变更时递增，触发 FTS 全量重建
FTS_TOKENIZER_VERSION = "jieba-search-v2"

_jieba: ModuleType | None = None
_jieba_ready = False
_init_lock = threading.Lock()

# 自定义词典（add_words 注册，初始化时一次性并入 jieba）
_pending_words: set[str] = set()

# 至少含一个 CJK/字母/数字字符的 token 才有索引价值（过滤纯标点）
_USEFUL_TOKEN_RE = re.compile(r"[一-鿿A-Za-z0-9]")

_CJK_RUN_RE = re.compile(r"[一-鿿]+")


def _cjk_bigrams(text: str) -> List[str]:
    """连续中文串的重叠 bigram（兜底召回：jieba 切碎/未登录词也能命中）。

    跨词边界的双字也可能很稀有，不能仅靠 BM25 判断其证据强度。
    """
    out: List[str] = []
    for run in _CJK_RUN_RE.findall(text):
        out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def _load_jieba() -> ModuleType | None:
    """加载 jieba 并应用待注册词典（线程安全，仅首个调用真正执行）。"""
    global _jieba, _jieba_ready
    with _init_lock:
        if _jieba_ready:
            return _jieba
        try:
            import jieba as _mod

            for word in sorted(_pending_words):
                if word:
                    _mod.add_word(word)
            _jieba = _mod
        except ImportError as exc:
            log(
                f"jieba 不可用，FTS 分词降级为 bigram（中文检索质量显著下降，"
                f"请安装依赖）: {exc}",
                "WARNING",
            )
            _jieba = None
        _jieba_ready = True
        return _jieba


def add_words(words: Iterable[str]) -> None:
    """注册自定义词（实体名/图谱节点/高频标签等），初始化前后的调用都生效。"""
    cleaned = {w.strip() for w in words if w and len(w.strip()) >= 2}
    if not cleaned:
        return
    if _jieba_ready:
        mod = _jieba
        if mod is not None:
            for word in sorted(cleaned):
                mod.add_word(word)
        return
    _pending_words.update(cleaned)


def available() -> bool:
    """jieba 是否可用（首次调用触发初始化）。"""
    return _load_jieba() is not None


def prepare_tokenizer() -> None:
    """提前装入索引与选段共用的词典。独立使用存储时仍可按需加载。"""
    if (mod := _load_jieba()) is not None:
        mod.initialize()


def _bigram_tokens(text: str) -> List[str]:
    """bigram 降级切分：中文 bigram（跳步=2）+ 英文原词。"""
    tokens: List[str] = []
    for word in text.split():
        cjk = [ch for ch in word if "一" <= ch <= "鿿"]
        if len(cjk) >= 2:
            for i in range(0, len(cjk) - 1, 2):
                tokens.append("".join(cjk[i:i + 2]))
            if len(cjk) > 2 and len(cjk) % 2 == 1:
                tokens.append("".join(cjk[-2:]))
        elif len(word) >= 2:
            tokens.append(word)
    return tokens


def _dedup_keep_order(tokens: Iterable[str]) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def tokenize_for_index(text: str) -> str:
    """索引侧分词：jieba 细粒度词 + CJK bigram 兜底，空格连接后写入 FTS。"""
    text = (text or "").strip()
    if not text:
        return ""
    mod = _load_jieba()
    if mod is None:
        tokens = _bigram_tokens(text)
    else:
        tokens = [t.strip() for t in mod.cut_for_search(text) if _USEFUL_TOKEN_RE.search(t)]
        tokens += _cjk_bigrams(text)
    # 分词去重会破坏同一标识内单词的相邻关系，原名作为完整短语再参与 FTS 匹配。
    tokens.extend(symbol_names(text))
    return " ".join(_dedup_keep_order(tokens))


def expand_terms(text: str, words: Iterable[str]) -> list[str]:
    """补充未登录词的相邻双字。索引查询和证据核验共享同一次分词。"""
    return _dedup_keep_order([*words, *_cjk_bigrams(text)])


def word_specificity(word: str) -> float:
    """词典中的常用中文词按自信息降权，未登录词和外语词保留原权重。"""
    if _jieba is None or word.isascii():
        return 1.
    frequency = _jieba.get_FREQ(word, 0)
    return 1 - math.log1p(frequency) / math.log1p(_jieba.dt.total) if frequency and _jieba.dt.total else 1.


def tokenize_for_query(text: str, *, expand: bool = True) -> List[str]:
    """搜索模式同时产出原词与词典子词。默认保留与索引一致的双字补充。"""
    text = (text or "").strip()
    if not text:
        return []
    mod = _load_jieba()
    raw = _bigram_tokens(text) if mod is None else mod.cut_for_search(text)
    tokens = _dedup_keep_order(t.strip() for t in raw if _USEFUL_TOKEN_RE.search(t))
    words = [word for word in tokens if len(word) >= 2]
    if not words and not re.search(r"[一-鿿]{2}", text):
        words = tokens  # 单字昵称等短查询
    return expand_terms(text, words) if expand else words
