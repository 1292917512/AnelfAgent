"""为心跳提供同一主体、同一专题的后续原件。索引只保存标签和编号。

模型按需读取待复核的公开原件。索引分批从既有事实生成，不调用模型。
日常召回及稳定前缀均不加载这张目录。
"""

from __future__ import annotations

import json

import aiosqlite

from ..note_references import Reference


async def init_topic_scope(db: aiosqlite.Connection) -> None:
    await db.execute("""CREATE TABLE IF NOT EXISTS topic_fact_scopes(
        subject TEXT NOT NULL, topic TEXT NOT NULL, mid INTEGER NOT NULL,
        PRIMARY KEY(subject,topic,mid)) WITHOUT ROWID""")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_scope_fact ON topic_fact_scopes(mid)")
    await db.execute("CREATE TABLE IF NOT EXISTS topic_scope_dirty(mid INTEGER PRIMARY KEY)")
    await db.execute("""CREATE VIEW IF NOT EXISTS explicit_topic_scopes AS
        SELECT DISTINCT s.value AS subject,t.value AS topic,m.id AS mid FROM memories m
        JOIN json_each(CASE WHEN json_valid(m.tags_json) THEN m.tags_json END) s
        JOIN json_each(CASE WHEN json_valid(m.tags_json) THEN m.tags_json END) t
        WHERE t.type='text' AND t.value GLOB 'topic:?*' AND s.type='text' AND (
            s.value GLOB 'project:?*' OR s.value GLOB 'user:?*' OR s.value GLOB 'group:?*'
            OR s.value GLOB 'entity:?*' OR s.value GLOB 'thing:?*' OR s.value='agent:self')
        AND m.importance>0 AND json_valid(m.metadata_json)
        AND coalesce(json_extract(m.metadata_json,'$.sensitivity'),'normal')='normal'""")
    claim_tag = Reference("tag", ("type:conclusion",)).key
    watching = f"EXISTS(SELECT 1 FROM note_links WHERE target='{claim_tag}')"
    await db.execute(f"""CREATE TRIGGER IF NOT EXISTS topic_scope_insert AFTER INSERT ON memories
        WHEN instr(NEW.tags_json,'"topic:')>0 AND {watching}
        BEGIN INSERT OR IGNORE INTO topic_scope_dirty VALUES(NEW.id); END""")
    await db.execute(f"""CREATE TRIGGER IF NOT EXISTS topic_scope_update AFTER UPDATE OF tags_json,metadata_json,importance ON memories
        WHEN (instr(OLD.tags_json,'"topic:')>0 OR instr(NEW.tags_json,'"topic:')>0) AND
        (OLD.tags_json IS NOT NEW.tags_json OR (OLD.importance>0)!=(NEW.importance>0) OR
         json_extract(CASE WHEN json_valid(OLD.metadata_json) THEN OLD.metadata_json END,'$.sensitivity') IS NOT
         json_extract(CASE WHEN json_valid(NEW.metadata_json) THEN NEW.metadata_json END,'$.sensitivity'))
        BEGIN DELETE FROM topic_fact_scopes WHERE mid=NEW.id;
        INSERT OR IGNORE INTO topic_scope_dirty SELECT NEW.id WHERE {watching} OR NEW.id<=(
          SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='topic_scope_cursor'); END""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS topic_scope_delete AFTER DELETE ON memories
        BEGIN DELETE FROM topic_fact_scopes WHERE mid=OLD.id; DELETE FROM topic_scope_dirty WHERE mid=OLD.id; END""")
    await db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('topic_scope_cursor','0')")


async def backfill_scopes(db: aiosqlite.Connection, pinned: set[int], limit: int) -> None:
    # 已部署库按主键推进；新写入优先从脏集合消费，两者同一事务确认。
    changed = "SELECT mid FROM topic_scope_dirty ORDER BY mid LIMIT ?"
    await db.execute(f"INSERT OR IGNORE INTO topic_fact_scopes SELECT * FROM explicit_topic_scopes WHERE mid IN ({changed})", (limit,))
    await db.execute(f"DELETE FROM topic_scope_dirty WHERE mid IN ({changed})", (limit,))
    await db.execute("INSERT OR IGNORE INTO topic_fact_scopes SELECT * FROM explicit_topic_scopes WHERE mid IN "
                     "(SELECT value FROM json_each(?))", (json.dumps(sorted(pinned)),))
    checkpoint = await (await db.execute("SELECT value FROM schema_meta WHERE key='topic_scope_cursor'")).fetchone()
    cursor = int(checkpoint[0]) if checkpoint else 0
    rows = list(await db.execute_fetchall("SELECT id FROM memories WHERE id>? ORDER BY id LIMIT ?", (cursor, limit)))
    if rows:
        if not cursor and len(rows) == limit:
            await db.execute("INSERT OR IGNORE INTO topic_fact_scopes SELECT * FROM explicit_topic_scopes WHERE mid IN "
                             "(SELECT id FROM memories ORDER BY id DESC LIMIT ?)", (limit,))
        await db.execute("INSERT OR IGNORE INTO topic_fact_scopes SELECT * FROM explicit_topic_scopes WHERE mid BETWEEN ? AND ?",
                         (rows[0][0], rows[-1][0]))
        await db.execute("UPDATE schema_meta SET value=? WHERE key='topic_scope_cursor'", (str(rows[-1][0]),))


async def scoped_successors(db: aiosqlite.Connection, mid: int, limit: int, through: int | None) -> list[int]:
    # 每个精确组合只读一个主键窗口，长专题在后续心跳继续。
    pairs = await db.execute_fetchall("SELECT subject,topic FROM topic_fact_scopes WHERE mid=?", (mid,))
    found: set[int] = set()
    for subject, topic in pairs:
        rows = await db.execute_fetchall("""SELECT mid FROM topic_fact_scopes
            WHERE subject=? AND topic=? AND mid>? AND mid<=? ORDER BY mid DESC LIMIT ?""",
            (subject, topic, mid, through if through is not None else (1 << 63) - 1, limit))
        found.update(r[0] for r in rows)
    return sorted(found, reverse=True)[:limit]
