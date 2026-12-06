"""T11-5:审批端点验收(run → pending → approve/deny → HTTP 全链路)。

红线口径:HTTP 层零审批逻辑——approve / deny 纯转发 Runner.approve / deny,
挂起判定 / 快照校验 / TTL / 执行回填全在内核;GET /pending 的权威面是内核
checkpoint 快照(非进程内缓存,部分批准后仍准确)。
"""

from __future__ import annotations

import json
import time
from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.tool import tool
from mainspring.types import HookVerdict, Message, RunContext, ToolCall, Usage
from mainspring_server import create_app

# 装配底座是 sqlite 落盘,外挂缺失即整文件跳过
pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")

_EXECUTED: list[str] = []  # 工具真实执行记录:挂起必须发生在执行之前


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
        return None  # 仅观察:协议成员齐备(runtime_checkable isinstance 才放行)


@tool
def echo(text: str) -> str:
    """原样返回输入。"""
    _EXECUTED.append(f"echo:{text}")
    return text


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


@pytest.fixture(autouse=True)
def _clean_executed() -> None:
    _EXECUTED.clear()


def _make_app(
    tmp_path: Any,
    model_responses: list[Any],
    *,
    previewer: Any = None,
    run_config: RunConfig | None = None,
) -> tuple[Any, TestModel]:
    from mainspring_session_sqlite import open_sqlite

    store, checkpoint = open_sqlite(tmp_path / "approvals.db")
    model = TestModel(model_responses)
    agent = Agent(
        name="approvals-test",
        instructions="测试助手",
        model=model,
        tools=[echo],
        hooks=[RequireApproval({"echo"})],
    )
    runner = Runner(store=store, checkpoint=checkpoint)
    app = create_app(runner=runner, agent=agent, previewer=previewer, run_config=run_config)
    return app, model


async def _start_pending_run(client: AsyncClient, app: Any) -> tuple[str, Any]:
    """发起 run 并等到挂起:task 正常结束(status=pending),返回 (run_id, channel)。"""
    run = await client.post("/runs", json={"message": "帮我 echo 一下"})
    assert run.status_code == 202, run.text
    run_id = run.json()["run_id"]
    channel = app.state.ms.registry.get(run_id)
    assert channel is not None and channel.task is not None
    await channel.task
    return run_id, channel


async def test_run_pending_approve_finished_full_chain(tmp_path: Any) -> None:
    """硬验收①:run → pending → approve → finished 全链路 HTTP 用例。"""
    app, model = _make_app(
        tmp_path,
        [_calls_response("c1", "echo", {"text": "hi"}), "已批准,任务完成"],
        previewer=lambda call: {"tool": call.name, "arguments": call.arguments},
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id, channel = await _start_pending_run(client, app)
        assert _EXECUTED == []  # 挂起点在工具执行之前

        # 挂起态:GET /pending 列出待审批调用 + 注入预览器渲染的 preview
        pending = await client.get(f"/runs/{run_id}/pending")
        assert pending.status_code == 200, pending.text
        calls = pending.json()["calls"]
        assert len(calls) == 1
        assert calls[0]["call_id"] == "c1"
        assert calls[0]["name"] == "echo"
        assert calls[0]["reason"] == "写操作需人工确认"
        assert calls[0]["preview"] == {"tool": "echo", "arguments": '{"text": "hi"}'}

        # 未知 run → 404(权威面是 checkpoint:无快照即未知)
        miss = await client.get("/runs/ghost/pending")
        assert miss.status_code == 404

        # 批准 → 内核执行并恢复循环 → finished
        approved = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert approved.status_code == 200, approved.text
        body = approved.json()
        assert body["decision"] == "approve"
        assert body["status"] == "finished"
        assert body["message"] == "已批准,任务完成"
        assert _EXECUTED == ["echo:hi"]

        # 恢复执行的事件进同一 channel,SSE 流以 RUN_FINISHED 收尾(流绑定终态)
        assert [item["type"] for item in channel.buffer][-1] == "RUN_FINISHED"

        # 终态后 pending → 409
        after = await client.get(f"/runs/{run_id}/pending")
        assert after.status_code == 409
    model.assert_exhausted()


async def test_deny_backfills_is_error_and_model_sees_reason(tmp_path: Any) -> None:
    """硬验收②:deny 后工具结果回填 is_error=True,运行继续且模型收到拒绝理由。"""
    app, model = _make_app(
        tmp_path,
        [_calls_response("c1", "echo", {"text": "hi"}), "好的,我改走别的路径"],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id, _channel = await _start_pending_run(client, app)

        denied = await client.post(
            f"/runs/{run_id}/deny", json={"call_id": "c1", "reason": "今天不跑 echo"}
        )
        assert denied.status_code == 200, denied.text
        body = denied.json()
        assert body["decision"] == "deny"
        assert body["status"] == "finished"
        assert body["message"] == "好的,我改走别的路径"
        assert _EXECUTED == []  # 被拒调用不执行

        # 模型视角:第二轮调用的历史里,该调用是 is_error 的 tool 消息,理由可见
        second = model.calls[-1]
        tool_messages = [m for m in second.messages if m.role == "tool"]
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "c1"
        assert tool_messages[0].tool_is_error is True
        assert "今天不跑 echo" in tool_messages[0].text_content()

        # 未注入 previewer:GET /pending 的 preview 为 None(不伪造)
        # (此 run 已终态,用第二个挂起 run 验——共用装配面,None 是缺省口径)
        app2, _m2 = _make_app(tmp_path, [_calls_response("c2", "echo", {"text": "y"})])
        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://t") as client2:
            run2, _ch2 = await _start_pending_run(client2, app2)
            listing = await client2.get(f"/runs/{run2}/pending")
            assert listing.json()["calls"][0]["preview"] is None
    model.assert_exhausted()


async def test_repeated_approve_is_rejected_not_reexecuted(tmp_path: Any) -> None:
    """硬验收③(幂等面):同一挂起重复 approve 不重复执行——内核按非法裁决拒绝。"""
    app, model = _make_app(
        tmp_path,
        [_calls_response("c1", "echo", {"text": "hi"}), "完成"],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id, _channel = await _start_pending_run(client, app)

        first = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert first.status_code == 200
        assert _EXECUTED == ["echo:hi"]

        # 重复 approve:快照已终态,内核 AgentRunError → 409,工具不二次执行
        again = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert again.status_code == 409
        assert _EXECUTED == ["echo:hi"]

        # 未知 call_id 同样 409(终态下内核先拦状态)
        ghost = await client.post(f"/runs/{run_id}/approve", json={"call_id": "ghost"})
        assert ghost.status_code == 409

        # 完全未知的 run → 404(无快照)
        nobody = await client.post("/runs/ghost/approve", json={"call_id": "c1"})
        assert nobody.status_code == 404
    model.assert_exhausted()


async def test_ttl_expiry_returns_410_and_kernel_closes_pending(tmp_path: Any) -> None:
    """硬验收③(TTL 面):审批窗过期 → 410,pending 已被内核按 deny/ttl_expired 收口。"""
    cfg = RunConfig(approval_ttl=timedelta(minutes=10))
    app, model = _make_app(
        tmp_path,
        [_calls_response("c1", "echo", {"text": "hi"})],
        run_config=cfg,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id, channel = await _start_pending_run(client, app)

        # 把挂起时刻改早:等价于审批人 10 分钟后才点按钮(内核口径 = 落库 saved_at)
        runner = app.state.ms.runner
        snapshot = await runner.checkpoint.load_run(run_id)
        assert snapshot is not None
        snapshot.saved_at = time.time() - 3600
        await runner.checkpoint.save_step(run_id, snapshot)

        expired = await client.post(f"/runs/{run_id}/approve", json={"call_id": "c1"})
        assert expired.status_code == 410, expired.text

        # 内核已把全部 pending 按 deny/ttl_expired 收口:GET /pending → 409(非挂起)
        after = await client.get(f"/runs/{run_id}/pending")
        assert after.status_code == 409

        assert _EXECUTED == []  # 过期即拒绝,不执行
        # 收口事件进事件面(approval_resolved 经 AG-UI CUSTOM 通道,name=协议事件名)
        names = [item.get("name", "") for item in channel.buffer]
        assert "mainspring.approval_resolved" in names, names
    model.assert_exhausted()  # TTL 收口不恢复模型:脚本只耗第一条
