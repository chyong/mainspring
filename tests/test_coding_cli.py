"""T10-8 CLI REPL:渲染快照 / 审批 y-n / 命令转发 / 断电恢复 / 零业务逻辑守卫。

CI 全程禁网:用例底座是 TestModel 与 tmp_path 里的 sqlite,不碰任何 API key。
真实方言(Ollama)驱动的对话式改码走 ``examples/coding_cli_ollama_smoke.py``
单独人工实跑(既有纪律:环境依赖的验收不混进 CI 假绿,结果不并入自动化门禁)。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import (
    CoderREPL,
    SafetyPolicy,
    TerminalSink,
    TodoBoard,
    build_coding_agent,
    build_coding_tools,
    default_run_config,
    preview_diff_payload,
    render_event,
    render_pending,
)
from test_resume import ScriptModel

ROOT = Path(__file__).resolve().parents[1]
CLI_SOURCE = ROOT / "extras" / "mainspring-coding-tools" / "mainspring_coding_tools" / "cli.py"


def _event(kind: str, **payload: Any) -> RunEvent:
    return RunEvent(
        run_id="run_1",
        step_id=0,
        seq=0,
        type=kind,
        payload=payload,  # type: ignore[arg-type]
    )


def _calls(*specs: tuple[str, str, dict[str, Any]]) -> ModelResponse:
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


class ScriptedInput:
    """逐行喂输入,用完抛 EOFError 让 REPL 收尾;记录所有提示符便于断言交互顺序。"""

    def __init__(self, *lines: str) -> None:
        self.lines = list(lines)
        self.prompts: list[str] = []

    async def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)


class RecordingSink:
    """写屏 + 留事件:验证恢复路径的事件流,同时保留终端渲染出口。"""

    def __init__(self, write: Any) -> None:
        self.events: list[RunEvent] = []
        self._write = write

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)
        text = render_event(event, ansi=False)
        if text:
            self._write(text)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    @property
    def run_id(self) -> str:
        return self.events[0].run_id


def _assembly(root: Path, model: TestModel | ScriptModel) -> tuple[SafetyPolicy, Agent]:
    policy = SafetyPolicy(root)
    return policy, build_coding_agent(model, build_coding_tools(policy), policy)


def _runner(sink: Any) -> Runner:
    return Runner(sink=sink)


def _repl(
    runner: Runner,
    policy: SafetyPolicy,
    agent: Agent,
    source: ScriptedInput,
    output: list[str],
    **extra: Any,
) -> CoderREPL:
    return CoderREPL(
        runner=runner,
        agent_for=lambda _name: agent,
        model_name="test-model",
        policy=policy,
        write=output.append,
        read_line=source,
        ansi=False,
        **extra,
    )


def test_render_event_covers_stream_tool_and_terminal_events() -> None:
    """逐类型渲染:流式文本原样吐出,工具 / 审批 / 终态带中文标签;ANSI 可关。"""
    assert (
        render_event(_event("llm_delta", delta={"type": "text", "text": "中文片段"}), ansi=False)
        == "中文片段"
    )
    assert render_event(_event("llm_call"), ansi=False) is None
    started = render_event(_event("run_started", agent_name="mainspring-coder"), ansi=False)
    assert started is not None and "run_1" in started and "开始" in started
    tool = render_event(
        _event(
            "tool_call",
            name="write_file",
            result={
                "is_error": False,
                "content": '<tool_result>{"unified_diff": "--- a/x\\n+++ b/x"}</tool_result>',
            },
        ),
        ansi=False,
    )
    assert tool is not None and "[tool] write_file" in tool and "--- a/x" in tool
    finished = render_event(
        _event(
            "run_finished",
            finish_reason="stop",
            total_usage={"input_tokens": 3, "output_tokens": 4},
        ),
        ansi=False,
    )
    assert finished is not None and "完成" in finished and "tokens=3+4" in finished
    failed = render_event(
        _event("run_failed", exception_type="Boom", message_redacted="炸了"), ansi=False
    )
    assert failed is not None and "失败" in failed
    colored = render_event(_event("run_started", agent_name="x"), ansi=True)
    assert colored is not None and "\x1b[" in colored


def test_render_pending_shows_readonly_diff_preview(tmp_path: Path) -> None:
    """审批卡片展示 diff,但预览绝不落盘:y/n 之前文件必须还是原文。"""
    target = tmp_path / "src" / "发条.py"
    target.parent.mkdir()
    target.write_text("发条供力\n", encoding="utf-8")
    policy = SafetyPolicy(tmp_path)
    call = ToolCall(
        id="c1",
        name="edit_file",
        arguments=json.dumps(
            {"path": "src/发条.py", "old_string": "发条供力", "new_string": "擒纵控速"},
            ensure_ascii=False,
        ),
    )
    preview = preview_diff_payload(policy, call)
    card = render_pending(call, preview, ansi=False)

    assert preview["previewable"] is True and preview["kind"] == "preview"
    assert "--- a/src/发条.py" in preview["unified_diff"]
    assert "+擒纵控速" in preview["unified_diff"]
    assert "待审批 edit_file" in card and "call_id: c1" in card and "擒纵控速" in card
    assert target.read_text(encoding="utf-8") == "发条供力\n"  # 预览只读


def test_bash_preview_never_fakes_a_diff() -> None:
    call = ToolCall(id="c2", name="bash", arguments='{"command": "pytest -q"}')
    preview = preview_diff_payload(SafetyPolicy(ROOT), call)
    assert preview["previewable"] is False
    assert preview["command"] == "pytest -q"
    assert "pytest -q" in render_pending(call, preview, ansi=False)


def test_cli_module_has_no_business_logic() -> None:
    """静态守卫:CLI 不认识方言 / 后端 / 工具执行,只认注入的 Runner 与回调。"""
    source = CLI_SOURCE.read_text(encoding="utf-8")
    forbidden = (
        "mainspring_session_sqlite",
        "subprocess",
        "ToolRegistry",
        "build_model",
        "ollama",
        "sqlite3",
        "open_sqlite",
        "os.system",
    )
    for token in forbidden:
        assert token not in source, f"CLI 层混入了业务依赖:{token}"
    assert "from mainspring.runner import Runner" in source
    assert "preview_diff_payload" in source


async def test_commands_only_forward_and_never_start_a_run() -> None:
    """/help /new /model /resume 的转发形态:命令本身不触发任何模型调用。"""
    sink = ListSink()
    runner = _runner(sink)
    model = TestModel(["不该被调用"])
    policy, agent = _assembly(ROOT, model)
    output: list[str] = []
    source = ScriptedInput("/help", "/new", "/model other", "/quit")
    repl = _repl(runner, policy, agent, source, output)

    assert await repl.run() == 0
    assert model.call_count == 0  # 命令没有偷偷跑模型
    assert sink.events == []  # 也没有偷偷发事件
    assert repl.session_id == "coding-2"
    assert any("/resume" in line for line in output)
    assert any("模型切换为 other" in line for line in output)
    assert source.prompts[-1].endswith("> ")


async def test_approval_yes_writes_and_no_leaves_file_untouched(tmp_path: Path) -> None:
    """挂起 → 展示 diff → y 批准落写 / n 拒绝改道,两条真实 HITL 链。"""
    target = tmp_path / "notes" / "中文.txt"
    for answer, expected_text, expect_write in (
        ("y", "已写入并核对 diff。", True),
        ("n", "审批被拒,我改用只读方式说明。", False),
    ):
        if target.exists():
            target.unlink()  # 两轮各自从「文件不存在」起步,否则 n 的零改动断言被上一轮污染
        model = TestModel(
            [
                _calls(("c1", "write_file", {"path": "notes/中文.txt", "content": "发条供力\n"})),
                expected_text,
            ]
        )
        policy, agent = _assembly(tmp_path, model)
        sink = RecordingSink(lambda _text: None)
        runner = _runner(sink)
        output: list[str] = []
        source = ScriptedInput("写一段笔记", answer, "/quit")
        repl = _repl(runner, policy, agent, source, output)

        assert await repl.run() == 0
        assert target.exists() is expect_write
        card = "\n".join(output)
        assert "待审批 write_file" in card
        assert any("批准? [y/N]" in prompt for prompt in source.prompts)
        decisions = [event.payload["decision"] for event in sink.of_type("approval_resolved")]
        assert decisions == ["approve" if expect_write else "deny"]
        if not expect_write:
            denied = [
                event
                for event in sink.of_type("tool_call")
                if event.payload.get("result", {}).get("is_error")
            ]
            assert denied and "终端拒绝" in denied[0].payload["result"]["content"]
        model.assert_exhausted()


async def test_normal_turn_never_warns_about_missing_snapshot(tmp_path: Path) -> None:
    """真机冒烟回归二:正常结束的 run 没有挂起快照,不该误报「挂起快照不可读」。"""
    model = TestModel(["直接回答,不调工具。"])
    policy, agent = _assembly(tmp_path, model)
    output: list[str] = []
    runner = _runner(RecordingSink(output.append))
    source = ScriptedInput("你好", "/quit")
    repl = _repl(runner, policy, agent, source, output)

    assert await repl.run() == 0
    model.assert_exhausted()
    assert "挂起快照不可读" not in "\n".join(output)
    assert "待审批" not in "\n".join(output)


async def test_second_approval_after_resume_does_not_hit_session_busy(tmp_path: Path) -> None:
    """真机冒烟回归:approve 续跑后模型再次调写 / 执行工具,CLI 必须继续裁决。

    旧实现只处理 stream 结束时的第一批 pending,第二次挂起无人收口,run 停在 pending、
    Session 保持 active;下一句话就会撞 SessionBusy。这里用两次真实挂起把它钉死。
    """
    model = TestModel(
        [
            _calls(("c1", "write_file", {"path": "notes.txt", "content": "发条供力\n"})),
            _calls(("c2", "bash", {"command": "echo ok"})),
            "改完并跑过验证。",
        ]
    )
    policy, agent = _assembly(tmp_path, model)
    sink = RecordingSink(lambda _text: None)
    runner = _runner(sink)
    output: list[str] = []
    source = ScriptedInput("改文件并验证", "y", "y", "/quit")
    repl = _repl(runner, policy, agent, source, output)

    assert await repl.run() == 0
    model.assert_exhausted()
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "发条供力\n"
    decisions = [event.payload["decision"] for event in sink.of_type("approval_resolved")]
    assert decisions == ["approve", "approve"]
    cards = "\n".join(output)
    assert "待审批 write_file" in cards and "待审批 bash" in cards
    assert sum("批准? [y/N]" in prompt for prompt in source.prompts) == 2
    assert sink.of_type("run_failed") == []


async def test_ctrl_c_routes_to_shutdown_and_returns_130(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ctrl+C 路径:显式调 Runner.shutdown 落库,退出码 130,提示 /resume。"""
    runner = _runner(ListSink())
    shutdown_calls: list[int] = []

    async def fake_shutdown() -> int:
        shutdown_calls.append(1)
        return 1

    monkeypatch.setattr(runner, "shutdown", fake_shutdown)
    model = TestModel(["不该被调用"])
    policy, agent = _assembly(ROOT, model)
    output: list[str] = []

    class InterruptInput:
        async def __call__(self, prompt: str) -> str:
            raise KeyboardInterrupt

    repl = CoderREPL(
        runner=runner,
        agent_for=lambda _name: agent,
        model_name="test-model",
        policy=policy,
        write=output.append,
        read_line=InterruptInput(),
        ansi=False,
    )
    assert await repl.run() == 130
    assert shutdown_calls == [1]
    assert "已中断" in "\n".join(output) and "/resume" in "\n".join(output)
    assert model.call_count == 0


async def test_power_loss_then_resume_in_a_fresh_process(tmp_path: Path) -> None:
    """断电级中断:sqlite 落 cancelled 快照 → 新 Runner / 新 REPL 用 /resume 续跑。"""
    pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
    from mainspring_session_sqlite import open_sqlite

    from examples.coding_cli import build_coder_runner, list_resumable

    db = tmp_path / "coder.db"
    store, checkpoint = open_sqlite(db)
    sink = ListSink()
    runner = Runner(store=store, checkpoint=checkpoint, sink=sink)
    blocked = ScriptModel(
        [_calls(("c1", "todo_add", {"title": "读代码"}))],
        block_until=asyncio.Event(),
        block_from=2,
        started=asyncio.Event(),
    )
    policy, agent = _assembly(tmp_path, blocked)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            runner.run(
                agent,
                "按步骤改代码",
                session=runner.session("coding"),
                deps=TodoBoard(),
                cfg=default_run_config(),
            ),
            timeout=1.0,
        )
    run_id = sink.run_id
    snapshot = await checkpoint.load_run(run_id)
    assert snapshot is not None and snapshot.status == "cancelled"
    assert list_resumable(db) == [run_id]

    # 模拟进程重启:全新的 store / checkpoint / sink / REPL,只剩同一份 sqlite 文件
    output: list[str] = []
    runner2 = build_coder_runner(db, ansi=False)
    recorder = RecordingSink(output.append)
    runner2.sink = recorder
    fresh_model = TestModel(["已从快照恢复并跑完"])
    _, agent2 = _assembly(tmp_path, fresh_model)
    source = ScriptedInput("/resume", "/quit")

    async def resumable() -> list[str]:
        return list_resumable(db)

    repl = _repl(
        runner2,
        policy,
        agent2,
        source,
        output,
        list_resumable=resumable,
    )
    assert await repl.run() == 0

    assert f"恢复 {run_id}" in "\n".join(output)
    assert repl.last_run_id == run_id
    started = recorder.of_type("run_started")
    assert started and started[0].payload.get("resumed") is True
    fresh_model.assert_exhausted()
    final = await checkpoint.load_run(run_id)
    assert final is not None and final.status in {"running", "finished", "cancelled"}


def test_console_helpers_cover_utf8_and_resumable_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows cp936 坑位:装配层显式 UTF-8;可恢复 run 的查询只认三类状态。"""
    # CLI 装配层(examples/coding_cli.py)模块级依赖 sqlite 外挂
    pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
    from examples.coding_cli import configure_console, list_resumable

    class FakeStream:
        def __init__(self) -> None:
            self.encoding = "cp936"
            self.errors = "strict"

        def reconfigure(self, *, encoding: str, errors: str) -> None:
            self.encoding, self.errors = encoding, errors

    stdout, stderr = FakeStream(), FakeStream()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    configure_console()
    assert (stdout.encoding, stdout.errors) == ("utf-8", "replace")
    assert (stderr.encoding, stderr.errors) == ("utf-8", "replace")
    assert list_resumable(tmp_path / "missing.db") == []


def test_package_entrypoint_is_installed() -> None:
    """P1-4:包已发 PyPI,安装后必须能直接运行(python -m / console script)。"""
    import tomllib

    from mainspring_coding_tools.__main__ import main

    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    package = ROOT / "extras" / "mainspring-coding-tools" / "pyproject.toml"
    scripts = tomllib.loads(package.read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts["mainspring-coder"] == "mainspring_coding_tools.__main__:main"


def test_cli_assembly_injects_sandbox_engine() -> None:
    """P0-3:CLI 装配显式注入 M8 引擎,不让 bash 工具静默退回 LocalEngine。"""
    pytest.importorskip("mainspring_sandbox")  # 可选外挂:extras-isolation 矩阵跳过
    # CLI 装配层(examples/coding_cli.py)模块级依赖 sqlite 外挂
    pytest.importorskip("mainspring_session_sqlite", reason="缺 mainspring-session-sqlite 外挂")
    from examples.coding_cli import COMMAND_POLICY, build_command_engine

    engine = build_command_engine("subprocess")
    assert type(engine).__name__ == "SubprocessEngine"
    assert engine.check_available() is None
    # 引擎最小环境不继承 PATH;装配层必须白名单透传,否则命令一律 not found
    assert COMMAND_POLICY.env_allowlist == ("PATH",)
    cli = (ROOT / "examples" / "coding_cli.py").read_text(encoding="utf-8")
    assert "engine=build_command_engine(args.engine)" in cli


def test_terminal_sink_is_the_only_render_exit() -> None:
    """TerminalSink 覆盖恢复路径事件:approve 后发出的事件不进 stream,也必须能渲染。"""
    output: list[str] = []
    sink = TerminalSink(output.append, ansi=False)
    asyncio.run(sink.emit(_event("approval_resolved", call_id="c1", decision="approve")))
    asyncio.run(sink.emit(_event("llm_call")))
    assert len(output) == 1 and "approve" in output[0]
    assert render_event(_event("run_finished", finish_reason="stop"), ansi=False)
