"""T15-②a / T15-⑭b 状态持久化验收:会话索引跨进程重启不丢。

默认装配(session backend=postgres)下,侧栏会话登记表落 pg `ms_sessions` 表
(与内容同库,零文件);非 pg 档退 JSON(``--session-index`` 默认
``.mainspring/sessions.json``)。server 重启(= 新建 index / app 指向同一库存)
后列表照常恢复,历史消息仍由 core store 读回。会话内容与登记分离:内容在
store,登记在 apps 层索引——本文件同时锁这条边界(重启后 store 为空,列表仍在,
消息数为 0)。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.config import MainspringConfig, ModelConfig, SessionConfig
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import Runner
from mainspring.tracing import ConsoleSink
from mainspring.types import Message, ToolCall, Usage
from mainspring_coding_tools import SafetyPolicy
from mainspring_server import create_app

# 装配入口注入 sandbox 引擎、登记表走 SQLite:两个外挂缺一即整文件跳过。
# 依赖用 importorskip 表达,CI 的 extras-isolation 不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
from mainspring_server.__main__ import (
    DEFAULT_SESSION_INDEX,
    build_general_agent,
    build_persistent_runner,
)
from mainspring_session_sqlite import (
    SQLiteCheckpoint,
    SQLiteSessionStore,
)


def _make_app(index_path: Path | None) -> Any:
    """最小对话装配:默认 dev 装配的会话登记行为与工具无关,纯对话即可。"""
    agent = Agent(
        name="persistence-test",
        instructions="测试助手",
        model=TestModel(["回答"]),
    )
    return create_app(runner=Runner(), agent=agent, session_index_path=index_path)


async def _wait_pending(client: AsyncClient, run_id: str) -> dict[str, Any]:
    """轮询审批快照:挂起是异步的,写类工具挂起后 pending 端点才有数据。"""
    for _ in range(100):
        response = await client.get(f"/runs/{run_id}/pending")
        if response.status_code == 200:
            return response.json()
        await asyncio.sleep(0.02)
    pytest.fail("审批快照未在超时内出现")


async def test_default_session_index_constant_is_persistent_path() -> None:
    """默认装配口径:索引默认指向 .mainspring/sessions.json(非 None = 落盘)。"""
    assert Path(".mainspring") / "sessions.json" == DEFAULT_SESSION_INDEX


async def test_session_index_survives_restart(tmp_path: Path) -> None:
    """重启等价模拟:app1 登记两个会话 → 释放 → app2 同路径恢复列表。"""
    index_path = tmp_path / ".mainspring" / "sessions.json"
    app1 = _make_app(index_path)
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://t") as client:
        first = await client.post("/sessions", json={"session_id": "sess_a"})
        assert first.status_code == 201
        await client.post("/sessions", json={"session_id": "sess_b"})
        listed = await client.get("/sessions")
        assert listed.json()["count"] == 2
    # app1 释放(进程退出),文件必须已在磁盘上
    assert index_path.exists()

    # 「重启」:同一路径新建 server
    app2 = _make_app(index_path)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client2:
        after = await client2.get("/sessions")
        assert after.status_code == 200
        sessions = after.json()["sessions"]
        assert [s["session_id"] for s in sessions] == ["sess_a", "sess_b"]  # 创建序保留
        # 登记与内容分离:app2 的 store 是全新内存后端,历史为空但登记仍在
        assert all(s["message_count"] == 0 for s in sessions)
        # 恢复后的会话可直接续用:再次登记幂等,创建时间不重置
        again = await client2.post("/sessions", json={"session_id": "sess_a"})
        assert again.status_code == 201
        assert again.json()["created_at"] == sessions[0]["created_at"]


async def test_memory_sessions_opt_out_keeps_in_memory(tmp_path: Path) -> None:
    """--memory-sessions 语义 = session_index_path=None:不落盘。"""
    app = _make_app(None)
    assert app.state.ms.session_index._path is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/sessions", json={"session_id": "sess_x"})
        assert (await client.get("/sessions")).json()["count"] == 1
    # 无文件产生
    assert not (tmp_path / ".mainspring").exists()


# --------------------------------------------------------- ②b:挂起审批跨重启续跑

WRITE_PAYLOAD = {"path": "resume/snippet.txt", "content": "def add(a, b):\n    return a + b\n"}


def _sqlite_app(model: Any, db_path: Path) -> Any:
    """sqlite 同源装配(store + checkpoint 同文件)= 重启等价物;装配面与 dev 一致。"""
    config = MainspringConfig(
        model=ModelConfig(provider="openai", model="test-model"),
        session=SessionConfig(backend="sqlite", path=str(db_path)),
    )
    policy = SafetyPolicy(db_path.parent)
    agent, previewer = build_general_agent(config, policy=policy, model=model)
    return create_app(
        runner=Runner(
            store=SQLiteSessionStore(db_path),
            sink=ConsoleSink(),
            checkpoint=SQLiteCheckpoint(db_path),
        ),
        agent=agent,
        previewer=previewer,
    )


async def test_pending_approval_survives_restart_and_resumes(tmp_path: Path) -> None:
    """硬验收:写挂起 → 进程重启 → pending 仍可见 → approve → 续跑到落盘。"""
    db_path = tmp_path / ".mainspring" / "sessions.sqlite"

    # 共享 TestModel:app1 消费 write 轮,重启后 app2 续跑消费收尾轮
    model = TestModel(
        [
            ModelResponse(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="c1",
                            name="write_file",
                            arguments=json.dumps(WRITE_PAYLOAD, ensure_ascii=False),
                        )
                    ],
                ),
                usage=Usage(),
                finish_reason="tool_calls",
            ),
            ModelResponse(
                message=Message(role="assistant", content="重启后继续:已保存。"),
                usage=Usage(),
                finish_reason="stop",
            ),
        ]
    )

    app1 = _sqlite_app(model, db_path)
    run_id: str
    async with AsyncClient(transport=ASGITransport(app=app1), base_url="http://t") as client:
        created = await client.post("/runs", json={"message": "保存为 resume/snippet.txt"})
        assert created.status_code == 202, created.text
        run_id = created.json()["run_id"]
        # 挂起落库:快照在 sqlite checkpoint(save_step 先于 approval_pending);等待异步挂起
        pending = await _wait_pending(client, run_id)
        assert pending["calls"][0]["call_id"] == "c1"
    del app1  # 「进程退出」:registry 与内存 checkpoint 全部消失

    # 重启:全新 Runner / registry,仅同一 sqlite 文件
    app2 = _sqlite_app(model, db_path)
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client:
        # pending 权威面 = checkpoint 快照,与 registry 无关:照常可裁决
        pending = await client.get(f"/runs/{run_id}/pending")
        assert pending.status_code == 200, pending.text
        assert [call["call_id"] for call in pending.json()["calls"]] == ["c1"]

        approved = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "finished"  # 续跑到终态

        # 续跑事件经 sink 重建 channel:SSE 可重新订阅并重放全程
        events = await client.get(f"/runs/{run_id}/events")
        assert events.status_code == 200
        assert "RUN_FINISHED" in events.text

    model.assert_exhausted()  # 两轮模型调用都发生:write → 重启后续跑收尾

    # 硬验收:重启后批准的写操作真实落盘
    target = db_path.parent / "resume" / "snippet.txt"
    assert target.read_text(encoding="utf-8") == WRITE_PAYLOAD["content"]


async def test_build_persistent_runner_wires_sqlite_checkpoint(tmp_path: Path) -> None:
    """backend=sqlite → store 与 checkpoint 同源;memory → 保持内核默认。"""
    config = MainspringConfig(
        model=ModelConfig(provider="openai", model="test-model"),
        session=SessionConfig(backend="sqlite", path=str(tmp_path / "w.sqlite")),
    )
    runner = build_persistent_runner(config)
    assert isinstance(runner.store, SQLiteSessionStore)
    assert isinstance(runner.checkpoint, SQLiteCheckpoint)

    memory_config = MainspringConfig(model=ModelConfig(provider="openai", model="test-model"))
    assert build_persistent_runner(memory_config).checkpoint is not None  # 内核内存默认档


async def test_build_persistent_runner_wires_postgres_checkpoint() -> None:
    """backend=postgres → store 与 checkpoint 同源共享连接池(T15-⑭ pg 持久化默认档)。"""
    pytest.importorskip("mainspring_session_postgres", reason="缺 mainspring-session-postgres 外挂")
    import asyncpg
    from mainspring_session_postgres import PostgresCheckpoint, PostgresSessionStore

    postgres_dsn = "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
    try:
        probe = await asyncpg.connect(postgres_dsn, timeout=2)
    except Exception as exc:
        pytest.skip(f"Postgres 不可用({exc});请先启动 docker mainspring-postgres")
    else:
        await probe.close()

    config = MainspringConfig(
        model=ModelConfig(provider="openai", model="test-model"),
        session=SessionConfig(backend="postgres", url=postgres_dsn),
    )
    runner = build_persistent_runner(config)
    assert isinstance(runner.store, PostgresSessionStore)
    assert isinstance(runner.checkpoint, PostgresCheckpoint)
    await runner.checkpoint.aclose()  # 收口连接池,不留悬挂连接


async def test_session_index_pg_roundtrip() -> None:
    """T15-⑭b:dsn 档登记落 ms_sessions 表,新实例 load() 恢复(重启语义)。"""
    import asyncpg
    from mainspring_server.sessions import SessionIndex

    postgres_dsn = "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
    try:
        probe = await asyncpg.connect(postgres_dsn, timeout=2)
    except Exception as exc:
        pytest.skip(f"Postgres 不可用({exc});请先启动 docker mainspring-postgres")
    else:
        await probe.close()

    marker = uuid.uuid4().hex  # 随机标记防并发污染共享表
    sid_a, sid_b = f"sess_idx_{marker}_a", f"sess_idx_{marker}_b"
    index = SessionIndex(dsn=postgres_dsn)
    created = await index.create(sid_a)
    assert created["session_id"] == sid_a
    await index.create(sid_b)
    assert (await index.create(sid_a))["created_at"] == created["created_at"]  # 幂等先写者胜
    assert index.list_ids() == [sid_a, sid_b]
    assert await index.delete(sid_b) is True
    assert await index.delete(sid_b) is False  # 已删,再删静默 False
    await index.aclose()

    restored = SessionIndex(dsn=postgres_dsn)  # 重启 = 全新实例
    await restored.load()
    try:
        # 共享表里有迁移进来的真实历史登记,只按随机标记核对本次用例的行
        mine = [sid for sid in restored.list_ids() if sid.startswith(f"sess_idx_{marker}")]
        assert mine == [sid_a]
        assert restored.get(sid_a) is not None
        assert restored.get(sid_b) is None
    finally:
        assert await restored.delete(sid_a) is True  # 清场
        await restored.aclose()


def test_create_app_session_index_dsn_passthrough() -> None:
    """T15-⑭b:dsn 透传 = pg 档(不走 JSON);None = JSON 档(原行为)。"""
    dsn = "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
    pg_app = create_app(session_index_dsn=dsn)
    assert pg_app.state.ms.session_index.dsn == dsn
    json_app = create_app(session_index_path=Path("idx.json"))
    assert json_app.state.ms.session_index.dsn is None


# ------------------------------------------------- ④:压缩与预算默认开启


async def test_general_agent_enables_context_compression_by_default(
    tmp_path: Path,
) -> None:
    """T15-④ yaml `agent.context` 段缺省 = 压缩默认开(阈值 0.8);显式 false 才关。"""
    from mainspring.config import AgentConfig, ContextSection

    base = MainspringConfig(model=ModelConfig(provider="openai", model="test-model"))
    agent, _previewer = build_general_agent(
        base, policy=SafetyPolicy(tmp_path), model=TestModel([])
    )
    assert agent.context_policy is not None
    assert agent.context_policy.compact_threshold == 0.8

    explicit_off = MainspringConfig(
        model=ModelConfig(provider="openai", model="test-model"),
        agent=AgentConfig(context=ContextSection(enabled=False)),
    )
    agent_off, _ = build_general_agent(
        explicit_off, policy=SafetyPolicy(tmp_path), model=TestModel([])
    )
    assert agent_off.context_policy is None


async def test_run_budget_defaults_on_and_yaml_overrides() -> None:
    """T15-④ 运行预算默认档(24 轮 / 120k tokens);yaml 显式给预算则完整按 yaml。"""
    from mainspring.config import RunSection
    from mainspring.types import RunConfig
    from mainspring_server.__main__ import build_run_budget

    default = build_run_budget(
        MainspringConfig(model=ModelConfig(provider="openai", model="test-model"))
    )
    assert isinstance(default, RunConfig)
    assert default.max_turns == 24
    assert default.token_budget == 120_000

    explicit = build_run_budget(
        MainspringConfig(
            model=ModelConfig(provider="openai", model="test-model"),
            run=RunSection(max_turns=5, token_budget=1000, wall_clock="90s"),
        )
    )
    assert isinstance(explicit, RunConfig)
    assert explicit.max_turns == 5
    assert explicit.token_budget == 1000
    assert explicit.wall_clock is not None and explicit.wall_clock.total_seconds() == 90.0


# --------------------------------------------------------- ③c:bash 引擎平台选型


async def test_command_engine_platform_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    """T15-③ Windows 自动选 Job Object 引擎,POSIX 保持 SubprocessEngine。

    两档返回前都 check_available:能力缺失装配即红,不静默降级(本机 Windows
    真跑 Job 档;POSIX 分支经 monkeypatch 真跑选型,不依赖 CI 矩阵)。
    """
    import os as _os

    from mainspring_sandbox import SubprocessEngine
    from mainspring_server.__main__ import build_command_engine

    engine = build_command_engine()
    if _os.name == "nt":
        from mainspring_sandbox import WindowsJobEngine

        assert isinstance(engine, WindowsJobEngine)
    else:
        assert isinstance(engine, SubprocessEngine)

    # POSIX 分支显式验证:即便在 Windows 上,os.name=posix 也必须选默认档
    from mainspring_server import __main__ as entry

    monkeypatch.setattr(_os, "name", "posix")
    assert isinstance(entry.build_command_engine(), SubprocessEngine)
