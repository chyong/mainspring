"""T11-3:SSE 流式端点 + 运行触发验收。

三条硬验收:TestModel 驱动下 SSE 事件序列与终端 RunEvent 逐事件一致;断开重连
不重发已完成事件、不丢未读事件(游标);并发两连接互不串流。全程禁网
(ASGITransport 不走 socket,conftest 的 block_network 兜底)。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.config import LangfuseConfig
from mainspring.model import ModelResponse, TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ToolCall, Usage
from mainspring_server import create_app
from mainspring_server.agui import encode_run
from mainspring_server.trace_export import build_langfuse_downstream


def _calls_response(*specs: tuple[str, str, dict[str, Any]]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
                for call_id, name, args in specs
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


class ListSink:
    """终端事件对照组:与 FanoutSink 并挂,raw RunEvent 用于逐事件一致性断言。"""

    def __init__(self) -> None:
        self.events = []

    async def emit(self, event) -> None:
        self.events.append(event)


def _make_app(responses: list[Any], sink: ListSink) -> Any:
    from mainspring_coding_tools import TodoBindingHook, TodoBoard, build_todo_tools

    model = TestModel(responses)
    agent = Agent(
        name="server-test",
        instructions="测试助手",
        model=model,
        tools=build_todo_tools(),
        hooks=[TodoBindingHook()],
    )
    runner = Runner(sink=sink)
    app = create_app(runner=runner, agent=agent, deps_factory=TodoBoard)
    return app, model


def _make_app_downstream(responses: list[Any], downstream: list[Any]) -> Any:
    """下游导出档:FanoutSink 的 downstream 注入位走 create_app 完整装配面。"""
    from mainspring_coding_tools import TodoBindingHook, TodoBoard, build_todo_tools

    model = TestModel(responses)
    agent = Agent(
        name="server-test",
        instructions="测试助手",
        model=model,
        tools=build_todo_tools(),
        hooks=[TodoBindingHook()],
    )
    runner = Runner(sink=ListSink())
    app = create_app(
        runner=runner,
        agent=agent,
        deps_factory=TodoBoard,
        event_downstream=downstream,
    )
    return app, model


async def _post_run(client: AsyncClient, message: str = "记一条任务") -> str:
    response = await client.post("/runs", json={"message": message})
    assert response.status_code == 202, response.text
    return response.json()["run_id"]


async def _collect_sse(
    client: AsyncClient, url: str, stop_types: set[str], limit: int = 300
) -> list[dict[str, Any]]:
    """收 SSE 帧:id / event / data 三行一帧;收到 stop_types 任一帧后停。"""
    frames: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    async with client.stream("GET", url) as response:
        assert response.status_code == 200, response.status_code
        assert response.headers["content-type"].startswith("text/event-stream")
        async for line in response.aiter_lines():
            if line.startswith("id: "):
                current["id"] = int(line[4:])
            elif line.startswith("event: "):
                current["event"] = line[7:]
            elif line.startswith("data: "):
                current["data"] = json.loads(line[6:])
            elif line == "" and current:
                frames.append(current)
                current = {}
                if frames[-1]["event"] in stop_types or len(frames) >= limit:
                    break
    return frames


async def test_sse_events_match_terminal_run_events() -> None:
    """硬验收 1:SSE AG-UI 序列 == encode_run(终端 RunEvent),逐事件一致。"""
    sink = ListSink()
    app, model = _make_app(
        [_calls_response(("c1", "todo_add", {"title": "读代码"})), "任务已记下"], sink
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _post_run(client)
        assert run_id.startswith("run_")
        frames = await _collect_sse(client, f"/runs/{run_id}/events", stop_types={"RUN_FINISHED"})

    model.assert_exhausted()  # 脚本全部用完:两轮模型调用都发生
    channel = app.state.ms.registry.get(run_id)
    assert channel is not None and channel.finished
    expected = encode_run(channel.raw_events, thread_id=run_id)
    assert [frame["data"] for frame in frames] == expected
    types = [item["type"] for item in expected]
    assert types[0] == "RUN_STARTED" and types[-1] == "RUN_FINISHED"
    assert "TOOL_CALL_START" in types and "TOOL_CALL_RESULT" in types  # 工具动线在流里可见
    assert all(frame["id"] == index for index, frame in enumerate(frames))  # 游标 id 单调


async def test_cursor_reconnect_no_repeat_no_loss() -> None:
    """硬验收 2:重连 cursor=N 只补发未读段;终态后重连仍可收全量(运行已死缓冲仍在)。"""
    sink = ListSink()
    app, _ = _make_app(
        [_calls_response(("c1", "todo_add", {"title": "读代码"})), "任务已记下"], sink
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _post_run(client)
        channel = app.state.ms.registry.get(run_id)
        assert channel is not None
        await channel.task  # POST 认领即返回,等运行跑完再验游标
        assert channel.finished
        assert len(channel.buffer) >= 4  # 至少 started + start/content + end + finished
        split = len(channel.buffer) - 2  # 已消费 2 帧,断开

        tail = await _collect_sse(
            client, f"/runs/{run_id}/events?cursor={split}", stop_types={"RUN_FINISHED"}
        )
        ids = [frame["id"] for frame in tail]
        assert ids[0] == split and ids == sorted(set(ids))  # 不重发已完成,游标严格递增
        assert [frame["data"] for frame in tail] == channel.buffer[split:]
        assert len(tail) == len(channel.buffer) - split  # 不丢未读

        again = await _collect_sse(client, f"/runs/{run_id}/events", stop_types={"RUN_FINISHED"})
        assert [frame["data"] for frame in again] == channel.buffer  # 全量重读一致

        over = await client.get(f"/runs/{run_id}/events?cursor={len(channel.buffer) + 1}")
        assert over.status_code == 409  # 游标越界显式拒绝,不静默


async def test_unknown_run_is_404() -> None:
    sink = ListSink()
    app, _ = _make_app(["hi"], sink)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/runs/run_missing/events")).status_code == 404
        assert (await client.post("/runs", json={"message": ""})).status_code == 422


async def test_two_runs_two_connections_no_cross_stream() -> None:
    """硬验收 3:并发两 run 各自 SSE 只含自己 runId 的事件,互不串流。"""
    sink = ListSink()
    app, model = _make_app(
        [
            _calls_response(("a1", "todo_add", {"title": "甲的任务"})),
            _calls_response(("b1", "todo_add", {"title": "乙的任务"})),
            "甲完成",
            "乙完成",
        ],
        sink,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_a, run_b = await asyncio.gather(_post_run(client, "甲"), _post_run(client, "乙"))
        assert run_a != run_b
        frames_a, frames_b = await asyncio.gather(
            _collect_sse(client, f"/runs/{run_a}/events", stop_types={"RUN_FINISHED"}),
            _collect_sse(client, f"/runs/{run_b}/events", stop_types={"RUN_FINISHED"}),
        )
    model.assert_exhausted()

    for run_id, frames in ((run_a, frames_a), (run_b, frames_b)):
        started = [f["data"]["runId"] for f in frames if f["event"] == "RUN_STARTED"]
        finished = [f["data"]["runId"] for f in frames if f["event"] == "RUN_FINISHED"]
        assert started == [run_id] and finished == [run_id]  # 全程只讲自己的 run
    # 终端事件流里两个 run 的事件都到过 sink:串流只可能发生在路由层
    registry = app.state.ms.registry
    assert registry.get(run_a) is not None and registry.get(run_b) is not None
    assert {e.run_id for e in registry.get(run_a).raw_events} == {run_a}
    assert {e.run_id for e in registry.get(run_b).raw_events} == {run_b}


async def test_downstream_receives_redacted_events() -> None:
    """下游导出:Langfuse 等面板 sink 收到与通道同一份脱敏事件,run 收口即全量。"""
    downstream = ListSink()
    app, model = _make_app_downstream(
        [_calls_response(("c1", "todo_add", {"title": "读代码"})), "任务已记下"],
        [downstream],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _post_run(client)
        channel = app.state.ms.registry.get(run_id)
        assert channel is not None
        await channel.task
        frames = await _collect_sse(client, f"/runs/{run_id}/events", stop_types={"RUN_FINISHED"})
    model.assert_exhausted()
    assert downstream.events, "下游 sink 一条都没收到:FanoutSink 没转发"
    assert {e.run_id for e in downstream.events} == {run_id}  # 只收自己的 run
    assert downstream.events[-1].type == "run_finished"  # 收口事件也转发(写分前置)
    # 下游与通道同源:逐事件一一对应(同一份脱敏对象语义,非重放)
    assert [e.type for e in downstream.events] == [e.type for e in channel.raw_events]
    assert len(frames) == len(channel.buffer)


async def test_downstream_failure_does_not_break_run() -> None:
    """下游导出挂了只 warning 不上抛:面板是锦上添花,前端流与运行照常收口。"""

    class BrokenSink:
        async def emit(self, event: Any) -> None:
            raise RuntimeError("面板挂了")

    downstream = BrokenSink()
    app, model = _make_app_downstream(
        [_calls_response(("c1", "todo_add", {"title": "读代码"})), "任务已记下"],
        [downstream],
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        run_id = await _post_run(client)
        frames = await _collect_sse(client, f"/runs/{run_id}/events", stop_types={"RUN_FINISHED"})
    model.assert_exhausted()
    assert frames[-1]["event"] == "RUN_FINISHED"  # 运行照常收口
    assert frames[0]["event"] == "RUN_STARTED"


async def test_build_langfuse_downstream_unset_env_is_none(monkeypatch: Any) -> None:
    """yaml 与 env 均未配 = None 零开销:不 import 外挂、不建连接,默认行为不变。"""
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert build_langfuse_downstream() is None


def test_langfuse_yaml_enabled_false_overrides_env(monkeypatch: Any) -> None:
    """enabled: false 显式关闭:env 有 key 也不连(逃生门优先于自动判定)。"""
    from types import SimpleNamespace

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    config = SimpleNamespace(tracing=SimpleNamespace(langfuse=LangfuseConfig(enabled=False)))
    assert build_langfuse_downstream(config) is None


def test_langfuse_yaml_enabled_true_without_keys_hard_fails(monkeypatch: Any) -> None:
    """enabled: true 而 keys 在 yaml 与 env 都拿不到 = 装配即红,不静默降级。"""
    from types import SimpleNamespace

    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    config = SimpleNamespace(tracing=SimpleNamespace(langfuse=LangfuseConfig(enabled=True)))
    with pytest.raises(SystemExit, match="enabled: true"):
        build_langfuse_downstream(config)


def test_langfuse_yaml_keys_fill_missing_env(monkeypatch: Any) -> None:
    """key 来源优先级 yaml > env:env 只配一半时由 yaml 补齐,不再走未配置分支。"""
    from types import SimpleNamespace

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-from-env")
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    config = SimpleNamespace(
        tracing=SimpleNamespace(
            langfuse=LangfuseConfig(public_key="pk-from-yaml", secret_key="sk-from-yaml")
        )
    )
    # keys 齐全会走到 SDK 装配(本机装了 SDK),这里只验 key 拼装逻辑:打桩 langfuse_sink
    import sys

    import mainspring_langfuse as pkg

    captured: dict[str, str] = {}

    def fake_sink(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(pkg, "langfuse_sink", fake_sink)
    monkeypatch.setitem(sys.modules, "mainspring_langfuse", pkg)
    build_langfuse_downstream(config)
    assert captured["public_key"] == "pk-from-yaml"  # yaml 覆盖 env
    assert captured["secret_key"] == "sk-from-yaml"  # yaml 补齐 env 缺口


async def test_build_langfuse_downstream_missing_extra_hard_fails(monkeypatch: Any) -> None:
    """env 显式点名而外挂缺失 = 硬失败 SystemExit,不静默降级(与 --memory-db 同口径)。"""
    import builtins

    import pytest

    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "mainspring_langfuse":
            raise ImportError("外挂未安装(模拟)")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(SystemExit, match="mainspring-langfuse"):
        build_langfuse_downstream()


async def test_langfuse_export_flushes_on_finish() -> None:
    """终态即 flush:run_finished 到达才把批次推给服务端;aclose 等在途 flush 再关。"""
    from mainspring_server.trace_export import LangfuseExport

    class FakeSink:
        def __init__(self) -> None:
            self.events: list[str] = []
            self.flushed = 0
            self.closed = False

        async def emit(self, event: Any) -> None:
            self.events.append(event.type)

        def flush(self) -> None:
            self.flushed += 1

        def close(self) -> None:
            self.closed = True

    sink = FakeSink()
    export = LangfuseExport(sink)
    for type_ in ("run_started", "llm_call", "run_finished"):
        await export.emit(_event_stub(type_))
    assert sink.events == ["run_started", "llm_call", "run_finished"]
    # to_thread 异步调度,给在途任务一个让步窗口再断言
    for _ in range(10):
        if sink.flushed:
            break
        await asyncio.sleep(0)
    assert sink.flushed == 1  # 只有终态触发 flush
    await export.aclose()
    assert sink.closed
    await export.aclose()  # 幂等:重复收口无害


def _event_stub(type_: str) -> Any:
    from mainspring.types import RunEvent

    return RunEvent(
        run_id="run_test",
        parent_run_id=None,
        step_id=0,
        seq=0,
        type=type_,  # type: ignore[arg-type]
        payload={"agent_name": "t"},
    )
