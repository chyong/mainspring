"""T6-1:记忆后端契约(InMemory / SQLite-FTS / SQLite-LIKE / Postgres 共用同一套用例)。

SQLite 两路双跑即「FTS 与 LIKE 行为一致」的验收证明;FTS 不可用环境自动落 LIKE 路。
Postgres 路(T15-⑭)连不上本地 pg 自动跳过;ILIKE 档与 LIKE 档语义对齐即契约达标。
契约条文见 `MemoryBackend` docstring:幂等按 id(first write wins)、全词元命中、
updated_at 倒序取前 k、深拷贝隔离。
"""

from __future__ import annotations

import asyncio
import os
import tomllib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

# 可选外挂缺失即整文件跳过:依赖用 importorskip 表达,CI 不再手写 --ignore 名单
pytest.importorskip("mainspring_memory", reason="缺 mainspring-memory 外挂")
from mainspring_memory import (
    InMemoryBackend,
    MemoryBackend,
    MemoryRecord,
    MemoryScope,
    SqliteBackend,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

POSTGRES_DSN = os.environ.get(
    "MAINSPRING_TEST_POSTGRES_DSN",
    "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring",
)


async def _require_postgres() -> None:
    """pg 不可用即跳过(本地开发起 docker mainspring-postgres 即可全量跑)。"""
    try:
        connection = await asyncpg.connect(POSTGRES_DSN, timeout=2)
    except Exception as exc:
        pytest.skip(f"Postgres 不可用({exc});请先启动 docker mainspring-postgres")
    else:
        await connection.close()


@pytest.fixture(params=["inmemory", "sqlite-fts", "sqlite-like", "postgres"])
async def backend(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[MemoryBackend]:
    if request.param == "inmemory":
        yield InMemoryBackend()
        return
    if request.param == "postgres":
        await _require_postgres()
        from mainspring_memory.pg_backend import PostgresBackend

        # 随机表前缀 = 用例级表隔离(契约断言精确行数,不能共用共享表);
        # 用毕 drop,序列随表级联删除(SERIAL 序列 OWNED BY 列)
        prefix = f"ms_memtest_{uuid.uuid4().hex[:8]}_"
        pg_backend = PostgresBackend(POSTGRES_DSN, table_prefix=prefix)
        yield pg_backend
        await pg_backend.aclose()
        cleanup = await asyncpg.connect(POSTGRES_DSN)
        try:
            await cleanup.execute(f"DROP TABLE IF EXISTS {prefix}memories")
        finally:
            await cleanup.close()
        return
    yield SqliteBackend(tmp_path / "memory.db", use_fts=request.param == "sqlite-fts")


def _record(content: str, **overrides: object) -> MemoryRecord:
    return MemoryRecord(content=content, **overrides)  # type: ignore[arg-type]


async def test_implementations_satisfy_the_backend_protocol(backend: MemoryBackend) -> None:
    assert isinstance(backend, MemoryBackend)  # runtime_checkable Protocol,结构性契约


async def test_add_is_idempotent_by_record_id(backend: MemoryBackend) -> None:
    """同 id 幂等(first write wins):重复 add 是 no-op 而非覆盖或翻倍——上层可以放心
    全量重放,不用维护「写到哪里了」的偏移量(与 core SessionStore 语义对齐)。
    """
    first = await backend.add(_record("用户偏好深色主题", id="m1"))
    again = await backend.add(_record("后来改成了浅色", id="m1"))

    assert first.id == "m1"
    assert again.content == "用户偏好深色主题"  # 先写者胜:后到的同 id 被跳过
    assert len(await backend.list(MemoryScope())) == 1


async def test_add_without_id_assigns_and_keeps_distinct_records(backend: MemoryBackend) -> None:
    """无 id 照写且各自分配 id:幂等是「有身份才去重」,后端不得拿 None 当键吞掉记忆。"""
    first = await backend.add(_record("第一条"))
    second = await backend.add(_record("第二条"))

    assert first.id is not None and second.id is not None and first.id != second.id
    assert len(await backend.list(MemoryScope())) == 2


async def test_scope_isolation_by_agent_and_user(backend: MemoryBackend) -> None:
    """scope 双维隔离:命名空间是精确二元组,(agent-a, "") 与 (agent-a, u1) 互不可见,
    不是按 agent 前缀聚合。"""
    await backend.add(_record("A 的记忆", id="a", scope=MemoryScope(agent_id="agent-a")))
    await backend.add(_record("B 的记忆", id="b", scope=MemoryScope(agent_id="agent-b")))
    await backend.add(
        _record("A 下 user1 的记忆", id="c", scope=MemoryScope(agent_id="agent-a", user_id="u1"))
    )

    assert await backend.search(MemoryScope(agent_id="agent-a"), "记忆") != []
    assert [r.id for r in await backend.list(MemoryScope(agent_id="agent-a"))] == ["a"]
    agent_a_user1 = MemoryScope(agent_id="agent-a", user_id="u1")
    assert [r.id for r in await backend.list(agent_a_user1)] == ["c"]
    assert await backend.list(MemoryScope(agent_id="agent-c")) == []


async def test_search_requires_every_token_and_truncates_at_k(backend: MemoryBackend) -> None:
    """全词元命中 + 倒序 + k 截断:查询多词时缺一词即不命中;k 只留最近的。"""
    scope = MemoryScope(agent_id="agent")
    await backend.add(_record("用户偏好深色主题", id="old", updated_at=1.0, scope=scope))
    await backend.add(_record("用户常在夜里工作", id="mid", updated_at=2.0, scope=scope))
    await backend.add(_record("用户偏好深色 IDE 主题", id="new", updated_at=3.0, scope=scope))

    hits = await backend.search(scope, "用户 偏好")
    assert [r.id for r in hits] == ["new", "old"]  # updated_at 倒序
    assert [r.id for r in await backend.search(scope, "用户 偏好", k=1)] == ["new"]
    assert await backend.search(scope, "用户 偏好 深色 夜里") == []  # 缺「夜里」一词不命中
    assert await backend.search(scope, "用户 偏好", k=0) == []  # k<=0 契约为空


async def test_search_matches_chinese_by_character_and_ascii_case_insensitively(
    backend: MemoryBackend,
) -> None:
    """中文逐字命中(逐字切词的端到端验证);ASCII 大小写不敏感。"""
    await backend.add(_record("用户偏好 Python 和深色主题"))
    assert await backend.search(MemoryScope(), "偏好") != []
    assert await backend.search(MemoryScope(), "深色主题") != []
    assert await backend.search(MemoryScope(), "PYTHON") != []
    assert await backend.search(MemoryScope(), "rust") == []


async def test_empty_query_degrades_to_most_recent_k(backend: MemoryBackend) -> None:
    """空 / 空白查询 = 该 scope 最近 k 条(MemoryRecall 零上下文可召回的兜底)。"""
    scope = MemoryScope()
    await backend.add(_record("最早", id="m1", updated_at=1.0))
    await backend.add(_record("其次", id="m2", updated_at=2.0))
    await backend.add(_record("最新", id="m3", updated_at=3.0))

    assert [r.id for r in await backend.search(scope, "", k=2)] == ["m3", "m2"]
    assert [r.id for r in await backend.search(scope, "  \t ", k=1)] == ["m3"]


async def test_delete_removes_and_is_silent_when_missing(backend: MemoryBackend) -> None:
    record = await backend.add(_record("会被删掉"))
    assert record.id is not None

    await backend.delete(record.id)
    await backend.delete("不存在的 id")  # 静默,不抛错

    assert await backend.search(MemoryScope(), "删掉") == []
    assert await backend.list(MemoryScope()) == []


async def test_list_returns_scope_records_in_insertion_order(backend: MemoryBackend) -> None:
    """list 是写入序全量(与 search 的倒序不同):观测 / 治理场景按顺序翻库。"""
    scope = MemoryScope(agent_id="agent")
    await backend.add(_record("一", updated_at=9.9, scope=scope))
    await backend.add(_record("二", updated_at=1.0, scope=scope))

    assert [r.content for r in await backend.list(scope)] == ["一", "二"]


async def test_returned_records_are_copies_that_do_not_pollute_the_store(
    backend: MemoryBackend,
) -> None:
    """深拷贝纪律:入库后改原对象、读出后改结果,都不污染库存(core MemoryStore 同款)。"""
    record = _record("原文", metadata={"tag": "v1"})
    stored = await backend.add(record)

    record.content = "入库后篡改"  # type: ignore[assignment]
    stored.content = "读出后篡改"

    assert (await backend.search(MemoryScope(), "原文")) != []
    assert (await backend.search(MemoryScope(), "篡改")) == []


async def test_concurrent_add_of_same_batch_is_idempotent(backend: MemoryBackend) -> None:
    """并发下的幂等:两路 gather 写同一批,结果仍恰好一份(SQLite 串行不变量扛住并发)。"""
    records = [_record(str(index), id=f"m{index}") for index in range(5)]

    await asyncio.gather(backend.add(records[0]), backend.add(records[0]))
    for record in records:
        await backend.add(record)

    assert [r.id for r in await backend.list(MemoryScope())] == [f"m{index}" for index in range(5)]


def test_import_linter_lists_track_extras_directory() -> None:
    """F2 式守卫:extras/* 与 apps/* 目录和 import-linter 名单必须一致。

    M10 引入 apps 层后,root_packages 不再「只有 core + extras」,第 4 条契约
    (core / extras 禁 import apps)也随之出现。守卫改成**按目录自动枚举**:
    extras 名单从目录名推导,apps 导入名从各自 pyproject 的 build-backend
    module-name 读取(目录名带连字符,不能当 Python 包名猜)。手写名单必然漂移,
    新增任何一层漏登记都得红。
    """
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    extras = {
        f"mainspring_{path.name.removeprefix('mainspring-').replace('-', '_')}"
        for path in (REPO_ROOT / "extras").iterdir()
        if path.is_dir()
    }
    apps_root = REPO_ROOT / "apps"
    apps: set[str] = set()
    if apps_root.exists():
        for path in apps_root.iterdir():
            manifest = path / "pyproject.toml"
            if not (path.is_dir() and manifest.exists()):
                continue
            app_config = tomllib.loads(manifest.read_text(encoding="utf-8"))
            apps.add(app_config["tool"]["uv"]["build-backend"]["module-name"])

    linter = config["tool"]["importlinter"]
    assert set(linter["root_packages"]) == {"mainspring"} | extras | apps
    contracts = {c["name"]: c for c in linter["contracts"]}
    forbidden = contracts["core 不 import 任何外挂(M-1 红线)"]["forbidden_modules"]
    independent = contracts["外挂之间互不 import(T4-5:extras 只向 core 单向依赖)"]["modules"]
    assert set(forbidden) == extras
    assert set(independent) == extras
    layer = contracts["core 与全部 extras 禁 import 应用层(M10:apps 单向依赖)"]
    assert set(layer["forbidden_modules"]) == apps
    assert set(layer["source_modules"]) == {"mainspring"} | extras
