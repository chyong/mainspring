"""T10-4 命令执行工具:退出码 / 截断 / 超时 / 危险命令审计 / 根逃逸 / 引擎注入。

命令一律走项目名 ``python``(不传绝对路径解释器),否则会撞「绝对路径一律拒绝」的
路径白名单;这也是给模型的使用规范——命令里的路径必须相对项目根。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import ToolRegistry
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import (
    ApprovalHook,
    CommandPolicy,
    CommandSafetyHook,
    LocalEngine,
    SafetyPolicy,
    build_shell_tools,
    check_command,
)
from mainspring_coding_tools.shell import _engine_prefix


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]


def _registry(policy: SafetyPolicy, command_policy: CommandPolicy) -> ToolRegistry:
    registry = ToolRegistry()
    for instance in build_shell_tools(policy, command_policy=command_policy):
        registry.register(instance)
    return registry


async def _call(registry: ToolRegistry, command: str) -> Any:
    result = await registry.execute(
        ToolCall(id="c1", name="bash", arguments=json.dumps({"command": command}))
    )
    text = result.content.removeprefix("<tool_result>").removesuffix("</tool_result>").strip()
    return result, json.loads(text)


def _bash_call(command: str) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="bash",
                    arguments=json.dumps({"command": command}, ensure_ascii=False),
                )
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


async def test_exit_code_is_a_normal_result(tmp_path: Path) -> None:
    """非零退出码 + stderr 是正常工具结果,不转成 is_error 的框架错误。"""
    registry = _registry(SafetyPolicy(tmp_path), CommandPolicy(timeout_s=10.0))
    result, payload = await _call(
        registry, "python -c \"import sys; sys.stderr.write('boom'); sys.exit(3)\""
    )
    assert result.is_error is False
    assert payload["exit_code"] == 3
    assert "boom" in payload["stderr"]
    assert payload["tool"] == "bash" and payload["cwd"] == "."
    assert payload["timed_out"] is False


async def test_output_truncation_is_flagged(tmp_path: Path) -> None:
    registry = _registry(SafetyPolicy(tmp_path), CommandPolicy(timeout_s=10.0, max_output_chars=80))
    _result, payload = await _call(registry, "python -c \"print('x'*5000)\"")
    assert payload["truncated"] is True
    assert len(payload["stdout"]) < 200
    assert "输出已截断" in payload["stdout"]


async def test_timeout_terminates_and_flags(tmp_path: Path) -> None:
    registry = _registry(SafetyPolicy(tmp_path), CommandPolicy(timeout_s=0.3))
    _result, payload = await _call(registry, 'python -c "import time; time.sleep(3)"')
    assert payload["timed_out"] is True
    assert payload["exit_code"] != 0
    assert "进程已终止" in payload["text"]


async def test_utf8_output_is_explicit(tmp_path: Path) -> None:
    """PYTHONIOENCODING=utf-8 + decode:Windows 控制台中文不乱码。"""
    registry = _registry(SafetyPolicy(tmp_path), CommandPolicy(timeout_s=10.0))
    _result, payload = await _call(registry, "python -c \"print('发条供力')\"")
    assert "发条供力" in payload["stdout"]


async def test_dangerous_command_is_denied_with_hook_audit(tmp_path: Path) -> None:
    """危险命令命中即 deny:hook 事件留痕、tool_call 回填 is_error、命令零执行。"""
    marker = tmp_path / "marker.txt"
    marker.write_text("keep", encoding="utf-8")
    policy = SafetyPolicy(tmp_path)
    model = TestModel([_bash_call("rm -rf marker.txt"), "已改道"])
    agent = Agent(
        name="coding",
        instructions="编码助手",
        model=model,
        tools=build_shell_tools(policy),
        hooks=[CommandSafetyHook(policy), ApprovalHook(["bash"])],
    )
    sink = ListSink()
    result = await Runner(sink=sink).run(agent, "删掉标记文件")
    assert result.status == "finished"  # deny 回填后模型继续,不炸 run

    hooks = [
        event for event in sink.of_type("hook") if event.payload["hook_name"] == "command-safety"
    ]
    assert hooks and hooks[0].payload["verdict"] == "deny"
    assert "危险命令" in (hooks[0].payload["reason"] or "")
    tool_events = sink.of_type("tool_call")
    assert tool_events[0].payload["result"]["is_error"] is True
    assert marker.read_text(encoding="utf-8") == "keep"


def test_path_escape_variants_are_denied(tmp_path: Path, monkeypatch: Any) -> None:
    """``..`` / 绝对路径 / 符号链接三种逃逸形态全覆盖。"""
    policy = SafetyPolicy(tmp_path)
    with pytest.raises(ValueError, match=r"\.\."):
        check_command(policy, "cat ../outside.txt")
    with pytest.raises(ValueError, match="绝对路径"):
        check_command(policy, "cat /etc/passwd")
    with pytest.raises(ValueError, match="绝对路径"):
        check_command(policy, "cat C:/Windows/win.ini")

    outside = tmp_path.parent / "mainspring-outside-target"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        # Windows 未开开发者模式时无法建符号链接:改为模拟 resolve 判定根外,
        # 覆盖同一条检查分支(真机符号链接由 Path.resolve 消解,口径不变)。
        monkeypatch.setattr(SafetyPolicy, "contains", lambda self, target: False)
    with pytest.raises(ValueError):
        check_command(policy, "cat link/secret.txt")


def test_m8_engine_prefix_is_reused_without_import(tmp_path: Path) -> None:
    """M8 引擎的强隔离启动前缀经 command() 复用,外挂侧零 sandbox import。

    CI 的 ``extras-isolation`` 矩阵里会有一格不装 sandbox 外挂,此用例自动 skip;
    其余格(含本机)真跑,不假绿。
    """
    sandbox = pytest.importorskip("mainspring_sandbox")
    config = CommandPolicy(paths=(str(tmp_path),), env_allowlist=("MAINSprING_TEST",))
    from mainspring_coding_tools.shell import _WORKER_ARGV

    bwrap_argv = sandbox.BwrapEngine().command({}, config)
    assert bwrap_argv[0] == "bwrap"
    assert "--" in bwrap_argv
    assert tuple(bwrap_argv[-3:]) == _WORKER_ARGV
    assert _engine_prefix(sandbox.BwrapEngine(), config) == bwrap_argv[:-3]
    assert _engine_prefix(sandbox.SubprocessEngine(), config) == []
    assert isinstance(sandbox.SubprocessEngine().env(config), dict)


def test_unknown_engine_fails_at_assembly(tmp_path: Path) -> None:
    """引擎形状不对 / 能力缺失都在装配期报错,不静默降级到更弱的一档。"""

    class Broken:
        def check_available(self) -> None:
            return None

    with pytest.raises(TypeError, match="既不提供"):
        build_shell_tools(SafetyPolicy(tmp_path), engine=Broken())  # type: ignore[arg-type]

    class Missing:
        def check_available(self) -> None:
            raise RuntimeError("引擎不可用")

    with pytest.raises(RuntimeError, match="引擎不可用"):
        build_shell_tools(SafetyPolicy(tmp_path), engine=Missing())  # type: ignore[arg-type]


async def test_bash_shares_the_approval_chain(tmp_path: Path) -> None:
    """bash 与 T10-3 共用一条 HITL 链:安全命令也要先挂起再批准。"""
    policy = SafetyPolicy(tmp_path)
    model = TestModel([_bash_call('python -c "print(1)"'), "完成"])
    agent = Agent(
        name="coding",
        instructions="编码助手",
        model=model,
        tools=build_shell_tools(policy),
        hooks=[CommandSafetyHook(policy), ApprovalHook(["bash"])],
    )
    runner = Runner(sink=ListSink())
    pending = await runner.run(agent, "跑个命令")
    assert pending.status == "pending"
    finished = await runner.approve(pending.run_id, "c1", agent)
    assert finished is not None and finished.status == "finished"


def test_local_engine_env_is_minimal() -> None:
    """默认引擎零前缀 + 最小环境:PYTHONIOENCODING 显式 UTF-8,白名单外变量不继承。"""
    engine = LocalEngine()
    assert engine.shell_prefix(CommandPolicy()) == []
    env = engine.env(CommandPolicy(env_allowlist=("MAINSprING_NOT_SET",)))
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert "MAINSprING_NOT_SET" not in env
