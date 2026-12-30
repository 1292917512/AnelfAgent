"""FTS 分词器与 jieba 索引链路单元测试。"""

from __future__ import annotations

import pytest

from agent.memory.store.tokenizer import (
    add_words,
    available,
    tokenize_for_index,
    tokenize_for_query,
)

pytestmark = pytest.mark.skipif(not available(), reason="jieba 未安装")


def test_cold_start_compiles_dependency_without_warnings(tmp_path) -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = '''
import sys
from pathlib import Path
from unittest.mock import patch

with patch.object(sys, "pycache_prefix", sys.argv[1]):
    import jieba
    assert Path(jieba.__cached__).is_relative_to(sys.argv[1])
    for source in Path(jieba.__file__).parent.rglob("*.py"):
        compile(source.read_bytes(), str(source), "exec")

from agent.memory.store import tokenizer
tokenizer.prepare_tokenizer()
assert jieba.dt.initialized
tokenizer.prepare_tokenizer()
assert "新家" in tokenizer.tokenize_for_index("主人上周搬到了新家")
assert "哪里" in tokenizer.tokenize_for_query("他搬到哪里了")
print("tokenizer ready")
'''
    # 独立目录触发 jieba 冷编译，Anelf 的其他依赖沿用正常字节码路径。
    result = subprocess.run(
        [sys.executable, "-W", "error::SyntaxWarning", "-c", script, str(tmp_path / "bytecode")],
        cwd=Path(__file__).resolve().parents[4], env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "tokenizer ready" in result.stdout


class TestTokenizer:
    def test_index_tokenizes_chinese_words(self) -> None:
        tokens = tokenize_for_index("主人上周搬到了新家")
        assert "搬到" in tokens
        assert "新家" in tokens

    def test_query_covers_compound_words(self) -> None:
        # 精确模式可能切碎复合词，查询取并集保证长词可查
        tokens = tokenize_for_query("他搬到哪里了")
        assert "哪里" in tokens

    def test_english_passthrough(self) -> None:
        assert "cats" in tokenize_for_query("cats and coffee")

    def test_punctuation_filtered(self) -> None:
        tokens = tokenize_for_index("你好！！！？？")
        assert "！" not in tokens and "？" not in tokens

    def test_empty_input(self) -> None:
        assert tokenize_for_index("") == ""
        assert tokenize_for_query("  ") == []

    def test_custom_words(self) -> None:
        add_words(["安尔芙测试词"])
        assert "安尔芙测试词" in tokenize_for_index("这是安尔芙测试词的内容")


class TestFtsWithJieba:
    async def test_chinese_fts_hits(self, tmp_path) -> None:
        """回归：unicode61 整句 token 时代 bigram/词级查询不命中的问题。"""
        from agent.memory.memory_store import MemoryStore
        from agent.memory.memory_types import MemoryEntry, MemoryType

        store = MemoryStore(str(tmp_path / "m.db"))
        try:
            await store.add(MemoryEntry(
                memory_type=MemoryType.EPISODIC,
                content="主人上周搬到了新家，离公司更近了",
            ))
            hits = await store.search_fts("搬到", limit=5)
            assert len(hits) == 1
            hits = await store.search_fts("新家", limit=5)
            assert len(hits) == 1
        finally:
            await store.close()

    async def test_fts_update_and_delete_sync(self, tmp_path) -> None:
        from agent.memory.memory_store import MemoryStore
        from agent.memory.memory_types import MemoryEntry, MemoryType

        store = MemoryStore(str(tmp_path / "m.db"))
        try:
            mid = await store.add(MemoryEntry(
                memory_type=MemoryType.SEMANTIC, content="旧内容关于苹果",
            ))
            entry = await store.get(mid)
            assert entry is not None
            entry.content = "新内容关于香蕉"
            await store.update(entry, clear_embedding=True)
            assert await store.search_fts("香蕉", limit=5)
            assert not await store.search_fts("苹果", limit=5)
            await store.delete(mid)
            assert not await store.search_fts("香蕉", limit=5)
        finally:
            await store.close()

    async def test_fts_upgrade_publishes_memory_and_chunks_together(self, tmp_path, monkeypatch) -> None:
        import sqlite3

        from agent.memory.memory_store import MemoryStore
        from agent.memory.memory_types import MemoryEntry, MemoryType
        from agent.memory.store import tokenizer

        path = str(tmp_path / "index.db")
        store = MemoryStore(path)
        try:
            mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="scope 和 id 用 scope_id 关联"))
            await store.upsert_chunks([
                {"id": f"chunk{i}", "path": "docs/links.md", "start_line": i, "end_line": i,
                 "hash": str(i), "text": f"scope 和 key 用 scope_key 关联 {i}", "updated_ns": i}
                for i in range(1, 259)
            ])
            db = await store._get_db()
            await db.execute("UPDATE schema_meta SET value='old' WHERE key='fts_tokenizer_version'")
            await db.execute("UPDATE memories_fts SET content='old'")
            await db.execute("UPDATE chunks_fts SET text='old'")
            await db.commit()
        finally:
            await store.close()

        def fail_late(text: str) -> str:
            if text.endswith(" 258"):
                raise RuntimeError("interrupted")
            return tokenize_for_index(text)

        with monkeypatch.context() as patch:
            patch.setattr(tokenizer, "tokenize_for_index", fail_late)
            with pytest.raises(RuntimeError, match="interrupted"):
                await MemoryStore(path)._get_db()
        db_check = sqlite3.connect(path)
        try:
            assert db_check.execute("SELECT content FROM memories_fts").fetchone() == ("old",)
            assert db_check.execute("SELECT count(*) FROM chunks_fts WHERE text='old'").fetchone() == (258,)
        finally:
            db_check.close()
        for _ in range(2):
            store = MemoryStore(path)
            try:
                db = await store._get_db()
                version = await (await db.execute("SELECT value FROM schema_meta WHERE key='fts_tokenizer_version'")).fetchone()
                assert version and version[0] == tokenizer.FTS_TOKENIZER_VERSION
                assert (await store.search_fts("scope_id"))[0][0].id == mid
                assert len(await store.search_chunks_fts("scope_key", limit=300)) == 258
            finally:
                await store.close()
            monkeypatch.setattr(tokenizer, "tokenize_for_index", fail_late)

    async def test_version_increments_on_update(self, tmp_path) -> None:
        from agent.memory.memory_store import MemoryStore
        from agent.memory.memory_types import MemoryEntry, MemoryType

        store = MemoryStore(str(tmp_path / "m.db"))
        try:
            mid = await store.add(MemoryEntry(
                memory_type=MemoryType.SEMANTIC, content="初始内容",
            ))
            entry = await store.get(mid)
            assert entry is not None and entry.version == 1
            entry.content = "修订内容"
            await store.update(entry, clear_embedding=True)
            entry2 = await store.get(mid)
            assert entry2 is not None and entry2.version == 2
        finally:
            await store.close()
