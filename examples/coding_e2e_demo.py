"""M9 收官端到端验收(T10-9):真实仓库结构上的多文件改码动线,零 API key 可复现。

运行:
    uv run --no-sync python examples/coding_e2e_demo.py             # 回放轨(默认,CI 可跑)
    uv run --no-sync python examples/coding_e2e_demo.py --record    # 重录夹具 + 双轨比对

三段一次跑完,全部复用 CLI(T10-8)同一组装配件:
    A 动线   read → grep → 多次 edit → bash 跑测试 → todo 全程驱动,
             中途一次审批 deny 让模型改道;两个文件真实被改、unittest 真跑过;
    B 中断   阻塞模型 + wait_for 超时造 cancelled 快照,全新 Runner 用 resume 续跑;
    C 双轨   A 段的模型层走 RecordingModel / ReplayModel,夹具入库后默认回放,
             并比对事件类型序列 / 工具调用序列 / 最终文件字节三层。

**为什么工作区是临时目录而不是直接改本仓库**:验收脚本要能反复跑且不污染工作树,
故把本仓库的真实 Python 文件(``core/tool.py`` / ``core/types.py``)复制进临时工作区
当作「真实代码背景」,改动只落在同目录的三个演示文件上;脚本结束时由
TemporaryDirectory 回收。演示文件本身取自本仓库风格(UTF-8 / LF / unittest),
不是玩具占位符。真实模型轨见 T10-8 的 Ollama 冒烟,本卡主打可复现轨。

strict 口径:A 段含 bash 的 ``duration_ms`` 等非确定字段,整 run 进 strict 请求指纹
必然假红,故回放侧用「事件序列 + 工具序列 + 文件字节」三层比对;prompt / 工具清单
/ schema 的逐字 strict 锁由 T10-7 的 persona 回放夹具承担,两层不重复也不互相放宽。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from mainspring.agent import Agent
from mainspring.model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamEvent,
    TestModel,
)
from mainspring.runner import Runner
from mainspring.testing import (
    RecordingFixture,
    RecordingModel,
    ReplayModel,
    load_fixture,
    new_fixture,
    save_fixture,
)
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, ToolSpec, Usage
from mainspring_coding_tools import (
    CommandPolicy,
    SafetyPolicy,
    TodoBoard,
    build_coding_agent,
    build_coding_tools,
    default_run_config,
)
from mainspring_session_sqlite import open_sqlite

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "fixtures" / "coding_e2e.json"
CASE = "m9-e2e"

TASK = (
    "把 greeting.py 里的 greet 函数改名为 hello,同步更新 app.py 的导入与调用,"
    "最后用 python -m unittest -q 验证。多步任务用 todo 工具记录进度。"
)

_GREETING = 'def greet(name):\n    return "hello, " + name\n'
_APP = 'from greeting import greet\n\n\ndef main():\n    return greet("mainspring")\n'
_TEST = (
    "import unittest\n\nfrom app import main\n\n\n"
    "class AppTest(unittest.TestCase):\n"
    "    def test_main(self):\n"
    '        self.assertEqual(main(), "hello, mainspring")\n\n\n'
    'if __name__ == "__main__":\n    unittest.main()\n'
)


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]

    @property
    def run_id(self) -> str:
        return self.events[0].run_id


class BlockingModel(ChatModel):
    """B 段用:第 N 次调用卡住,配合 wait_for 超时制造「进程被 kill」现场。"""

    __test__ = False

    def __init__(
        self,
        *,
        block_from: int = 2,
        final: str = "完成",
        first: ModelResponse | None = None,
    ) -> None:
        super().__init__(
            profile=ModelProfile(model="script", context_window=8192, supports_tools=True),
            provider=Provider(name="test"),
        )
        self.block_from = block_from
        self.final = final
        self.first = first
        self.calls = 0
        self.gate: asyncio.Event | None = None

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        self.calls += 1
        if self.calls == 1 and self.first is not None:
            return self.first  # 先走完一步工具,让中断落在「步间」而不是第 0 步
        if self.calls >= self.block_from and self.gate is not None:
            await self.gate.wait()
        return ModelResponse(
            message=Message(role="assistant", content=self.final),
            usage=Usage(),
            finish_reason="stop",
        )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        response = await self.chat(messages, tools, settings)
        yield StreamEvent(type="text", text=response.message.text_content())
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


def _call(name: str, args: dict[str, Any], call_id: str = "c1") -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id=call_id,
                    name=name,
                    arguments=json.dumps(args, ensure_ascii=False),
                )
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def scripted_responses() -> list[ModelResponse | str]:
    """A 段完整动线:一次 deny 后模型改道(第 5 条 → 第 6 条),todo 贯穿首尾。

    **call_id 必须逐条唯一**:core 按 tool_call.id 幂等去重,首版图省事全用 "c1",
    结果第一次 todo_add 之后所有调用被静默吞掉、run 直接终答,审批脚本一个都没消耗
    (本机实跑才发现)。显式编号也让事件流 / 快照稳定可比对。
    """
    specs: list[tuple[str, dict[str, Any]]] = [
        ("todo_add", {"title": "定位 greet 的全部引用"}),
        ("glob", {"pattern": "*.py"}),
        ("grep", {"pattern": "greet"}),
        ("read_file", {"path": "greeting.py"}),
        # 这一次会被人工 deny:模型下一条改用带完整上下文的 edit(改道)
        (
            "edit_file",
            {
                "path": "greeting.py",
                "old_string": "def greet(name):",
                "new_string": "def hello(name):",
            },
        ),
        (
            "edit_file",
            {
                "path": "greeting.py",
                "old_string": 'def greet(name):\n    return "hello, " + name',
                "new_string": 'def hello(name):\n    return "hello, " + name',
            },
        ),
        (
            "edit_file",
            {
                "path": "app.py",
                "old_string": "from greeting import greet",
                "new_string": "from greeting import hello",
            },
        ),
        (
            "edit_file",
            {
                "path": "app.py",
                "old_string": 'return greet("mainspring")',
                "new_string": 'return hello("mainspring")',
            },
        ),
        ("bash", {"command": "python -m unittest -q"}),
        ("todo_update", {"id": "t1", "status": "in_progress"}),
        ("todo_list", {}),
    ]
    return [
        *[_call(name, args, f"c{index}") for index, (name, args) in enumerate(specs, 1)],
        "已把 greet 改名为 hello,同步 app.py 并跑过 unittest。",
    ]


def _tempdir(prefix: str) -> Any:
    """Windows 上 sqlite 连接随进程退出才释放,进程内清理会撞 WinError 32;
    库文件留在系统临时目录由 OS 回收,不让清理异常盖住验收结果。"""
    return tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True)


def _make_workspace(root: Path) -> None:
    """真实代码背景(本仓库文件)+ 三个演示文件;全部 UTF-8 / LF。"""
    for name, text in (
        ("greeting.py", _GREETING),
        ("app.py", _APP),
        ("test_app.py", _TEST),
    ):
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    real_core = root / "real_core"
    real_core.mkdir()
    for source in (ROOT / "core" / "tool.py", ROOT / "core" / "types.py"):
        (real_core / source.name).write_bytes(source.read_bytes())


def _agent(root: Path, model: ChatModel) -> tuple[SafetyPolicy, Agent]:
    from mainspring_sandbox import SubprocessEngine  # 可选外挂:运行时按需加载

    policy = SafetyPolicy(root)
    engine = SubprocessEngine()  # ①防误伤档:装配层显式注入,不退到 LocalEngine
    engine.check_available()
    tools = build_coding_tools(
        policy,
        engine=engine,
        command_policy=CommandPolicy(env_allowlist=("PATH",)),
    )
    return policy, build_coding_agent(model, tools, policy)


async def _drive(
    runner: Runner,
    agent: Agent,
    board: TodoBoard,
    decisions: list[str],
) -> tuple[str, list[RunEvent]]:
    """跑一轮并按脚本裁决挂起点;返回终答文本与事件流(与 CLI 相同的 core API)。"""
    sink = ListSink()
    runner.sink = sink
    result = await runner.run(
        agent,
        TASK,
        session=runner.session("e2e"),
        deps=board,
        cfg=default_run_config(),
    )
    while result.status == "pending":
        # 与 CLI 同口径:以 checkpoint 的 pending 集合为权威(恢复后可能二次挂起)
        snapshot = await runner.checkpoint.load_run(result.run_id)
        pending_calls = list(snapshot.pending) if snapshot else list(result.pending)
        if not pending_calls:
            break
        for pending in pending_calls:
            if not decisions:
                raise AssertionError(f"审批脚本用尽,但仍有 pending:{pending.call.name}")
            choice = decisions.pop(0)
            action: Callable[..., Awaitable[Any]] = (
                runner.approve if choice == "approve" else runner.deny
            )
            outcome = await action(
                result.run_id,
                pending.call.id,
                agent,
                deps=board,
                reason="M9 端到端验收:人工拒绝,请改道" if choice == "deny" else None,
            )
            if outcome is not None:
                result = outcome
    return (result.message.text_content() if result.message else ""), sink.events


def _tool_payload(event: RunEvent) -> dict[str, Any]:
    content = str(event.payload.get("result", {}).get("content", ""))
    body = content.strip()
    if body.startswith("<tool_result>") and body.endswith("</tool_result>"):
        body = body[len("<tool_result>") : -len("</tool_result>")].strip()
    parsed = json.loads(body)
    assert isinstance(parsed, dict)
    return parsed


async def run_lane(root: Path, model: ChatModel) -> dict[str, Any]:
    """A 段:完整动线 + 一次 deny 改道。"""
    _make_workspace(root)
    store, checkpoint = open_sqlite(root / "e2e.db")
    runner = Runner(store=store, checkpoint=checkpoint, sink=ListSink())
    _, agent = _agent(root, model)
    decisions = ["deny", "approve", "approve", "approve", "approve"]
    final_text, events = await _drive(runner, agent, TodoBoard(), decisions)
    assert not decisions, f"还有 {len(decisions)} 个审批脚本未消耗"

    # 「bash 跑测试」是真验:不发过命令就算,必须解析结构化 payload 断言 exit_code=0
    bash_events = [
        event
        for event in events
        if event.type == "tool_call" and event.payload.get("name") == "bash"
    ]
    assert bash_events, "动线里没有 bash 工具调用"
    bash_payloads = [_tool_payload(event) for event in bash_events]
    assert all(item["exit_code"] == 0 for item in bash_payloads), (
        f"unittest 未通过:{[item.get('stderr') for item in bash_payloads]}"
    )

    tool_names = [
        str(event.payload.get("name"))
        for event in events
        if event.type == "tool_call" and event.payload.get("name")
    ]
    resolved = [
        event.payload.get("decision") for event in events if event.type == "approval_resolved"
    ]
    finished = [event for event in events if event.type == "run_finished"]
    return {
        "event_types": [event.type for event in events],
        "tool_names": tool_names,
        "decisions": resolved,
        "final_text": final_text,
        "usage": finished[-1].payload.get("total_usage", {}) if finished else {},
        "greeting": (root / "greeting.py").read_text(encoding="utf-8"),
        "app": (root / "app.py").read_text(encoding="utf-8"),
    }


async def run_resume_lane(root: Path) -> dict[str, Any]:
    """B 段:断电级中断 → 全新 Runner resume 续跑。"""
    _make_workspace(root)
    db = root / "e2e.db"
    store, checkpoint = open_sqlite(db)
    sink = ListSink()
    runner = Runner(store=store, checkpoint=checkpoint, sink=sink)
    blocked = BlockingModel(
        block_from=2,
        first=_call("todo_add", {"title": "中断前的第一步"}, "b1"),
    )
    blocked.gate = asyncio.Event()
    _, agent = _agent(root, blocked)
    # 进程被 kill 的等价现场:超时取消后由 core 的取消收口落 cancelled 快照
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(
            runner.run(
                agent,
                TASK,
                session=runner.session("e2e"),
                deps=TodoBoard(),
                cfg=default_run_config(),
            ),
            timeout=1.0,
        )
    snapshot = await checkpoint.load_run(sink.run_id)
    assert snapshot is not None and snapshot.status == "cancelled", "中断未落库"

    store2, checkpoint2 = open_sqlite(db)
    sink2 = ListSink()
    runner2 = Runner(store=store2, checkpoint=checkpoint2, sink=sink2)
    _, agent2 = _agent(root, TestModel(["已从 cancelled 快照恢复"]))
    result = await runner2.resume(sink.run_id, agent2, deps=TodoBoard())
    started = sink2.of_type("run_started")
    assert started and started[0].payload.get("resumed") is True
    assert result.status == "finished"
    return {
        "run_id": sink.run_id,
        "snapshot_status": snapshot.status,
        "step_id": snapshot.step_id,
        "resumed_events": [event.type for event in sink2.events],
        "final_text": result.message.text_content() if result.message else "",
    }


def _assert_lanes_match(recorded: dict[str, Any], replayed: dict[str, Any]) -> None:
    """C 段双轨比对:事件类型序列 / 工具序列 / 裁决序列 / 最终文件字节四层。"""
    for key in ("event_types", "tool_names", "decisions", "greeting", "app"):
        assert recorded[key] == replayed[key], f"录制回放漂移:{key}"
    assert recorded["final_text"] == replayed["final_text"]


def _summary(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    tools: dict[str, int] = {}
    for name in a["tool_names"]:
        tools[name] = tools.get(name, 0) + 1
    return {
        "task": TASK,
        "event_count": len(a["event_types"]),
        "event_type_histogram": {
            kind: a["event_types"].count(kind) for kind in sorted(set(a["event_types"]))
        },
        "tool_calls": len(a["tool_names"]),
        "tool_histogram": tools,
        "approval_decisions": a["decisions"],
        "budget_limit": {
            "max_turns": default_run_config().max_turns,
            "token_budget": default_run_config().token_budget,
        },
        "budget_usage": a["usage"],
        "final_text": a["final_text"],
        "interrupted_run": b["run_id"],
        "resume_snapshot_status": b["snapshot_status"],
        "resume_step_id": b["step_id"],
        "resume_event_types": b["resumed_events"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M9 端到端验收(零 API key)")
    parser.add_argument(
        "--record", action="store_true", help="用 TestModel 脚本重录夹具并做双轨比对"
    )
    args = parser.parse_args(argv)

    if args.record:
        fixture: RecordingFixture = new_fixture(provider="testmodel", model="scripted", case=CASE)
        with _tempdir("mainspring-e2e-record-") as tmp:
            recorded = asyncio.run(
                run_lane(Path(tmp), RecordingModel(TestModel(scripted_responses()), fixture))
            )
        save_fixture(fixture, FIXTURE)
        with _tempdir("mainspring-e2e-replay-") as tmp:
            replayed = asyncio.run(run_lane(Path(tmp), ReplayModel(fixture, strict=False)))
        _assert_lanes_match(recorded, replayed)
        a = replayed
        print(f"夹具已写入 {FIXTURE},交互 {len(fixture.interactions)} 次,双轨比对通过")
    else:
        fixture = load_fixture(FIXTURE)
        with _tempdir("mainspring-e2e-") as tmp:
            a = asyncio.run(run_lane(Path(tmp), ReplayModel(fixture, strict=False)))

    with _tempdir("mainspring-e2e-resume-") as tmp:
        b = asyncio.run(run_resume_lane(Path(tmp)))

    # 动线硬验收:改了两个文件、unittest 真跑过、deny 后确实改道
    assert "def hello(name):" in a["greeting"]
    assert "from greeting import hello" in a["app"]
    assert 'return hello("mainspring")' in a["app"]
    assert "bash" in a["tool_names"]
    assert "deny" in a["decisions"]
    assert any("glob" in name for name in a["tool_names"]) and "grep" in a["tool_names"]
    assert any(name.startswith("todo_") for name in a["tool_names"])
    summary = _summary(a, b)
    print("\n===== M9 / T10-9 端到端验收摘要 =====")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("零 API key:模型层为脚本化响应 + 录制回放,预算消耗为脚本声明值(非真实计费)。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
