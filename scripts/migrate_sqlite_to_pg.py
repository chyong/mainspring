"""一次性迁移(T15-⑭):.mainspring/*.sqlite → 本地 Postgres,迁毕删除 sqlite 文件。

把 server 默认持久化从 SQLite 切到本地 Docker pg(mainspring-postgres 容器)后,
历史数据一次性搬进 pg,避免项目里残留 sqlite 数据文件:

    sessions.sqlite  messages 表 → ms_messages;runs 表 → ms_runs(同源 checkpoint)
    memory.sqlite    memories 表 → ms_memories(pg 记忆后端建表)
    sessions.json    会话登记表 → ms_sessions(T15-⑭b:侧栏索引也进 pg,零文件)

用法::

    uv run --no-sync python scripts/migrate_sqlite_to_pg.py            # 迁移 + 删文件
    uv run --no-sync python scripts/migrate_sqlite_to_pg.py --keep-files  # 只迁移不删

幂等:INSERT 前按 (session_id, message_id IS NOT DISTINCT FROM, payload) 存在性
检查(NULL message_id 也能正确去重),重跑不产生重复行。建表 DDL 直接 import 两个
后端模块的 schema(不复制 SQL,杜绝漂移)。全部校验通过才删文件,失败原样保留。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import asyncpg

# DSN 缺省与 mainspring.yaml session.url 同源(docker mainspring-postgres 容器)
DEFAULT_DSN = "postgresql://mainspring:mainspring@localhost:5432/mainspring"


async def _migrate_rows(
    pool: asyncpg.Pool,
    rows: list[tuple],
    *,
    label: str,
    insert_sql: str,
    exists_sql: str,
) -> tuple[int, int]:
    """通用迁移核:逐行 NOT EXISTS 幂等写入,返回 (源行数, 目标对上行数)。

    校验口径 = 迁移后按源行逐条存在性核对,对上行数必须等于源行数——而不是本次
    INSERT 计数,因为目标表里可能有先前写入,重跑必须幂等通过。
    """
    async with pool.acquire() as connection:
        for row in rows:
            await connection.execute(insert_sql, *row)
        matched = 0
        for row in rows:
            matched += await connection.fetchval(exists_sql, *row)
    if matched != len(rows):
        raise SystemExit(f"{label}: 校验失败——源 {len(rows)} 行,目标仅对上 {matched} 行")
    return len(rows), matched


_MESSAGES_INSERT = (
    "INSERT INTO ms_messages (session_id, message_id, payload) "
    "SELECT $1, $2, $3 WHERE NOT EXISTS ("
    "  SELECT 1 FROM ms_messages"
    "  WHERE session_id = $1"
    "    AND message_id IS NOT DISTINCT FROM $2"
    "    AND payload = $3)"
)
_MESSAGES_EXISTS = (
    "SELECT 1::int FROM ms_messages"
    " WHERE session_id = $1"
    "   AND message_id IS NOT DISTINCT FROM $2"
    "   AND payload = $3 LIMIT 1"
)
_RUNS_INSERT = (
    "INSERT INTO ms_runs (run_id, status, saved_at, payload) "
    "SELECT $1, $2, $3, $4 WHERE NOT EXISTS (SELECT 1 FROM ms_runs WHERE run_id = $1)"
)
_RUNS_EXISTS = "SELECT 1::int FROM ms_runs WHERE run_id = $1 LIMIT 1"
_MEMORIES_INSERT = (
    "INSERT INTO ms_memories (id, agent_id, user_id, content, metadata, created_at, updated_at) "
    "SELECT $1, $2, $3, $4, $5, $6, $7 WHERE NOT EXISTS (SELECT 1 FROM ms_memories WHERE id = $1)"
)
_MEMORIES_EXISTS = "SELECT 1::int FROM ms_memories WHERE id = $1 LIMIT 1"


async def migrate(dsn: str, data_dir: Path, *, keep_files: bool) -> None:
    sessions_db = data_dir / "sessions.sqlite"
    memory_db = data_dir / "memory.sqlite"

    # 建表 DDL 从各层模块 import(不复制 SQL):表结构永远与运行时实现对齐
    from mainspring_memory.pg_backend import _schema as memory_schema
    from mainspring_server.sessions import SESSIONS_SCHEMA, SESSIONS_UPGRADES
    from mainspring_session_postgres import _SCHEMA as session_schema

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
    try:
        async with pool.acquire() as connection:
            await connection.execute(session_schema)
            await connection.execute(memory_schema("ms_memories"))
            await connection.execute(SESSIONS_SCHEMA)
            for statement in SESSIONS_UPGRADES:
                await connection.execute(statement)

        summary: list[tuple[str, int]] = []

        if sessions_db.exists():
            source = sqlite3.connect(sessions_db)
            try:
                count, _ = await _migrate_rows(
                    pool,
                    source.execute(
                        "SELECT session_id, message_id, payload FROM messages ORDER BY seq"
                    ).fetchall(),
                    label="sessions.sqlite/messages → ms_messages",
                    insert_sql=_MESSAGES_INSERT,
                    exists_sql=_MESSAGES_EXISTS,
                )
                summary.append(("messages(会话历史)", count))
                count, _ = await _migrate_rows(
                    pool,
                    source.execute("SELECT run_id, status, saved_at, payload FROM runs").fetchall(),
                    label="sessions.sqlite/runs → ms_runs",
                    insert_sql=_RUNS_INSERT,
                    exists_sql=_RUNS_EXISTS,
                )
                summary.append(("runs(挂起审批快照)", count))
            finally:
                source.close()

        if memory_db.exists():
            source = sqlite3.connect(memory_db)
            try:
                count, _ = await _migrate_rows(
                    pool,
                    source.execute(
                        "SELECT id, agent_id, user_id, content, metadata, created_at, updated_at"
                        " FROM memories ORDER BY seq"
                    ).fetchall(),
                    label="memory.sqlite/memories → ms_memories",
                    insert_sql=_MEMORIES_INSERT,
                    exists_sql=_MEMORIES_EXISTS,
                )
                summary.append(("memories(长期记忆)", count))
            finally:
                source.close()

        # T15-⑭b:侧栏会话登记表一并进 pg,server 零文件
        index_path = data_dir / "sessions.json"
        if index_path.exists():
            data = json.loads(index_path.read_text(encoding="utf-8"))
            count, _ = await _migrate_rows(
                pool,
                [
                    (record["session_id"], float(record["created_at"]))
                    for record in data.get("sessions", {}).values()
                ],
                label="sessions.json → ms_sessions",
                # message_count 故意不写:迁移进来的老会话留 NULL = 待重算,
                # 避免把「明明有历史」误登记成 0 条
                insert_sql=(
                    "INSERT INTO ms_sessions (session_id, created_at) VALUES ($1, $2) "
                    "ON CONFLICT (session_id) DO NOTHING"
                ),
                exists_sql=(
                    "SELECT 1::int FROM ms_sessions"
                    " WHERE session_id = $1 AND created_at = $2 LIMIT 1"
                ),
            )
            summary.append(("sessions.json(会话登记表)", count))

        if not summary:
            print(f"{data_dir} 下没有可迁移的 sqlite / 登记文件,无事可做。")
            return

        print("迁移完成(全部通过存在性校验):")
        for label, count in summary:
            print(f"  {label}: {count} 行")
    finally:
        await pool.close()

    if keep_files:
        print("--keep-files:保留数据文件。")
        return

    # 全部校验通过才走到这里:删数据文件(sqlite 连带 WAL / SHM 边车,若有)
    for path in (sessions_db, memory_db):
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(path) + suffix)
            if candidate.exists():
                candidate.unlink()
                print(f"已删除 {candidate}")
    index_path = data_dir / "sessions.json"
    if index_path.exists():
        index_path.unlink()
        print(f"已删除 {index_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="把 .mainspring/*.sqlite 迁入本地 Postgres")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help=f"Postgres 连接串(默认 {DEFAULT_DSN})")
    parser.add_argument("--dir", default=".mainspring", help="sqlite 数据目录(默认 .mainspring)")
    parser.add_argument(
        "--keep-files",
        action="store_true",
        help="保留 sqlite 数据文件(默认:校验通过后全部删除)",
    )
    args = parser.parse_args()
    asyncio.run(migrate(args.dsn, Path(args.dir), keep_files=args.keep_files))


if __name__ == "__main__":
    sys.exit(main())
