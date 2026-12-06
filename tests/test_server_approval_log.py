"""T19:会话审批记录持久化 / 恢复验收。

红线口径:审批日志是**展示投影**,裁决权威仍是内核 checkpoint。这里锁四件事:
挂起时按会话登记并落盘;进程重启后 history 仍能投影出待裁决卡片(带 run_id);
重启态裁决(registry 里已无 channel)结果照样收口;TTL / 删除 / 单轮 run 的边界。

core 与 AG-UI 事件 wire 零改动:新增的只是 GET /history 的 additive 字段。
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.tool import tool
from mainspring.types import HookVerdict, Message, RunContext, ToolCall, Usage
from mainspring_server import create_app
from mainspring_server.approvals import ApprovalLog

# 装配底座是 sqlite 落盘,外挂缺失即整文件跳过
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")


class RequireApproval:
    """把指定工具升级为人工审批(Hook 侧唯一职责:给出裁决与理由)。"""

    name = "needs-approval"

    def __init__(self, tools: set[str], reason: str = "写操作需人工确认") -> None:
        self.tools = tools
        self.reason = reason

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if call.name in self.tools:
            return HookVerdict(action="require_approval", reason=self.reason)
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: Any, ctx: RunContext[Any]) -> None:
        return None


@tool
def echo(text: str) -> str:
    """原样返回输入。"""
    return text


@pytest.fixture(autouse=True)
def _isolate_active_sessions() -> Any:
    """挂起 run 会在 core 的类级 ``Session._ACTIVE`` 里留标记(全进程生效)。

    不清的话本文件的挂起用例会污染后续任何用同 id 的测试(实测把
    test_server_sessions 的重启用例撞成 409),前后各清一次做隔离。
    """
    from mainspring.session import Session

    Session._ACTIVE.clear()
    yield
    Session._ACTIVE.clear()


def _calls_response(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id=call_id, name=name, arguments=json.dumps(args))],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _make_app(
    root: Path, model_responses: list[Any], *, run_config: RunConfig | None = None
) -> Any:
    """与 T11-5 同款装配:sqlite store/checkpoint + JSON 会话索引(真实落盘)。"""
    from mainspring_session_sqlite import open_sqlite

    store, checkpoint = open_sqlite(root / "state.db")
    model = TestModel(model_responses)
    agent = Agent(
        name="approval-log-test",
        instructions="测试助手",
        model=model,
        tools=[echo],
        hooks=[RequireApproval({"echo"})],
    )
    return create_app(
        runner=Runner(store=store, checkpoint=checkpoint),
        agent=agent,
        session_index_path=root / "sessions.index.json",
        run_config=run_config,
    )


async def _start_pending(client: AsyncClient, app: Any, session_id: str) -> str:
    created = await client.post("/sessions", json={"session_id": session_id})
    assert created.status_code == 201, created.text
    run = await client.post("/runs", json={"message": "帮我 echo 一下", "session_id": session_id})
    assert run.status_code == 202, run.text
    run_id = str(run.json()["run_id"])
    channel = app.state.ms.registry.get(run_id)
    assert channel is not None and channel.task is not None
    await channel.task
    return run_id


def _history_approvals(body: dict[str, Any]) -> list[dict[str, Any]]:
    return list(body["approvals"])


async def test_pending_record_lands_in_history_and_survives_restart(tmp_path: Path) -> None:
    """硬验收①:挂起即登记;重建 app(模拟重启)后 history 仍投影待裁决卡片。"""
    app = _make_app(tmp_path, [_calls_response("c1", "echo", {"text": "hi"}), "已批准,完成"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _start_pending(client, app, "sess_t19_keep")
        first = (await client.get("/sessions/sess_t19_keep/history")).json()
        record = _history_approvals(first)[0]
        assert len(first["approvals"]) == 1
        assert {k: record[k] for k in ("call_id", "session_id", "run_id", "reason")} == {
            "call_id": "c1",
            "session_id": "sess_t19_keep",
            "run_id": run_id,
            "reason": "写操作需人工确认",
        }
        assert (record["status"], record["decision"], record["resolved_at"]) == (
            "pending",
            None,
            None,
        )
        assert record["created_at"] > 0
        # 消息投影一字未变(快照而非重放红线),审批信息是 additive 字段
        assert [m["role"] for m in first["messages"]] == ["user", "assistant"]
        assert (tmp_path / "approvals.json").exists()

    app2 = _make_app(tmp_path, [])
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client:
        await app2.state.ms.session_index.load()
        await app2.state.ms.approval_log.load()
        restored = (await client.get("/sessions/sess_t19_keep/history")).json()
        record = _history_approvals(restored)[0]
        assert record["status"] == "pending"
        assert record["run_id"] == run_id  # 恢复态卡片能重新指向正确的 run
        assert record["call_id"] == "c1"
        # 内核 checkpoint 也还在:GET /pending 照常返回,裁决可行
        pending = await client.get(f"/runs/{run_id}/pending")
        assert pending.status_code == 200
        assert [c["call_id"] for c in pending.json()["calls"]] == ["c1"]


async def test_restarted_process_resolves_and_history_shows_decision(tmp_path: Path) -> None:
    """硬验收②:重启后裁决(registry 无 channel)结果仍落盘,侧栏计数同步标脏。

    这是事件登记的盲区:approval_resolved 会进一个 thread_id=run_id 的新 channel,
    日志查不到该会话,所以裁决必须由 REST 路径显式登记(record_resolved 幂等)。
    """
    app = _make_app(tmp_path, [_calls_response("c1", "echo", {"text": "hi"}), "已批准,完成"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _start_pending(client, app, "sess_t19_resolve")
        before = (await client.get("/sessions")).json()["sessions"][0]
        assert before["message_count"] == 1  # 可见气泡:仅 user;挂起的工具调用载体无正文不数

    # 重启态:模型脚本重新装配(裁决会恢复执行,再走一轮模型)
    app2 = _make_app(tmp_path, ["已批准,完成"])
    async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client:
        await app2.state.ms.session_index.load()
        await app2.state.ms.approval_log.load()
        assert app2.state.ms.registry.get(run_id) is None  # 重启态:没有原 channel
        approved = await client.post(
            f"/runs/{run_id}/approve", json={"call_id": "c1", "reason": None}
        )
        assert approved.status_code == 200, approved.text
        record = _history_approvals(
            (await client.get("/sessions/sess_t19_resolve/history")).json()
        )[0]
        assert record["status"] == "resolved"
        assert record["decision"] == "approve"
        assert record["resolved_at"] is not None
        # T18 索引标脏的重启态补路:裁决往 store 追加消息后计数必须重算
        after = (await client.get("/sessions")).json()["sessions"][0]
        assert after["message_count"] == 2  # 可见气泡:user + 批准后的 assistant 回答


async def test_deny_and_delete_session_clear_records(tmp_path: Path) -> None:
    """硬验收③:deny 记成 deny;删除会话时展示记录一并清,不残留孤儿。"""
    app = _make_app(tmp_path, [_calls_response("c1", "echo", {"text": "hi"}), "已拒绝,收口"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _start_pending(client, app, "sess_t19_deny")
        denied = await client.post(
            f"/runs/{run_id}/deny", json={"call_id": "c1", "reason": "不批准"}
        )
        assert denied.status_code == 200, denied.text
        record = _history_approvals((await client.get("/sessions/sess_t19_deny/history")).json())[0]
        assert (record["status"], record["decision"]) == ("resolved", "deny")

        removed = await client.delete("/sessions/sess_t19_deny")
        assert removed.status_code == 200
        assert (await client.get("/sessions/sess_t19_deny/history")).status_code == 404
        assert app.state.ms.approval_log.list_for_session("sess_t19_deny") == []


async def test_ttl_expired_projected_as_expired_by_checkpoint_recheck(tmp_path: Path) -> None:
    """TTL 过期:内核把快照收口成 finished,读面把日志里仍 pending 的记录投影 expired。

    不复刻内核 TTL 判定,只读 checkpoint 状态,避免两处口径漂移。
    """
    cfg = RunConfig(approval_ttl=timedelta(minutes=10))
    app = _make_app(tmp_path, [_calls_response("c1", "echo", {"text": "hi"})], run_config=cfg)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _start_pending(client, app, "sess_t19_ttl")
        snapshot = await app.state.ms.runner.checkpoint.load_run(run_id)
        assert snapshot is not None
        snapshot.saved_at = time.time() - 3600
        await app.state.ms.runner.checkpoint.save_step(run_id, snapshot)

        expired = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert expired.status_code == 410, expired.text
        record = _history_approvals((await client.get("/sessions/sess_t19_ttl/history")).json())[0]
        assert record["status"] == "expired"
        assert record["decision"] == "deny"


async def test_single_turn_run_without_session_is_not_recorded(tmp_path: Path) -> None:
    """无会话 run 的 thread_id = run_id,索引里查不到:不制造孤儿展示记录。"""
    app = _make_app(tmp_path, [_calls_response("c1", "echo", {"text": "hi"})])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run = await client.post("/runs", json={"message": "单轮 echo"})
        assert run.status_code == 202, run.text
        channel = app.state.ms.registry.get(run.json()["run_id"])
        assert channel is not None and channel.task is not None
        await channel.task
        assert app.state.ms.approval_log.list_for_session(channel.thread_id) == []


def test_approval_log_json_roundtrip_and_idempotency(tmp_path: Path) -> None:
    """纯档验收:JSON 落盘 → 重建可读;重复挂起 / 重复裁决 / 未知裁决均幂等。"""

    async def scenario() -> None:
        path = tmp_path / "approvals.json"
        log = ApprovalLog(path)
        assert await log.record_pending("s1", "r1", "c1", "需确认") is True
        assert await log.record_pending("s1", "r1", "c1", "需确认") is False
        assert await log.record_resolved("r1", "c1", "approve", "") is True
        assert await log.record_resolved("r1", "c1", "approve", "") is False
        assert await log.record_resolved("r1", "c9", "deny", "") is False
        records = log.list_for_session("s1")
        assert len(records) == 1
        assert (records[0]["status"], records[0]["decision"]) == ("resolved", "approve")
        records[0]["status"] = "tampered"  # 返回副本:改它不污染内存权威
        assert log.list_for_session("s1")[0]["status"] == "resolved"
        assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1

        restored = ApprovalLog(path)
        assert restored.list_for_session("s1")[0]["call_id"] == "c1"
        await restored.delete_session("s1")
        assert restored.list_for_session("s1") == []
        assert ApprovalLog(path).list_for_session("s1") == []

    import asyncio

    asyncio.run(scenario())


def test_approval_log_fake_pg_uses_table_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    """pg 档:DDL / INSERT / UPDATE / DELETE 走 ms_approvals,load 全量拉回。"""

    class _FakePool:
        def __init__(self) -> None:
            self.executed: list[tuple[str, tuple[Any, ...]]] = []
            self.rows: list[dict[str, Any]] = []

        async def execute(self, sql: str, *args: Any) -> str:
            self.executed.append((sql, args))
            return "OK"

        async def fetch(self, sql: str) -> list[dict[str, Any]]:
            self.executed.append((sql, ()))
            return self.rows

        async def close(self) -> None:
            return None

    pool = _FakePool()

    async def fake_ensure_pool(_self: ApprovalLog) -> Any:
        return pool

    monkeypatch.setattr(ApprovalLog, "_ensure_pool", fake_ensure_pool)

    async def scenario() -> None:
        log = ApprovalLog(dsn="postgres://fake")
        await log.load()
        # DDL 在 _ensure_pool 里,被 fake 跳过了(真机 pg 冒烟覆盖);这里锁读面 SELECT
        assert any("FROM ms_approvals" in sql for sql, _ in pool.executed)
        await log.record_pending("s1", "r1", "c1", "需确认")
        assert any("INSERT INTO ms_approvals" in sql for sql, _ in pool.executed)
        assert log.list_for_session("s1")[0]["status"] == "pending"
        await log.record_resolved("r1", "c1", "approve", "")
        assert any("UPDATE ms_approvals" in sql for sql, _ in pool.executed)
        assert log.list_for_session("s1")[0]["decision"] == "approve"

        pool.rows = [
            {
                "call_id": "c1",
                "session_id": "s1",
                "run_id": "r1",
                "reason": "需确认",
                "status": "resolved",
                "decision": "deny",
                "created_at": 1.0,
                "resolved_at": 2.0,
            }
        ]
        restored = ApprovalLog(dsn="postgres://fake")
        await restored.load()
        assert restored.list_for_session("s1")[0]["decision"] == "deny"
        await log.load()
        assert log.list_for_session("s1")[0]["decision"] == "deny"
        await log.delete_session("s1")
        assert any("DELETE FROM ms_approvals" in sql for sql, _ in pool.executed)
        await log.aclose()

    import asyncio

    asyncio.run(scenario())
