"""T15-⑨ 后台任务工具:启动返回 job_id / 增量输出 / kill / 审批链 / 引擎钩子。

命令一律走项目名 ``python``(不传绝对路径解释器),与前台 bash 的路径白名单
同规范;长输出与多行轮询用 sleep + flush 保证可观察的增量窗口。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import ToolRegistry
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import (
    CommandPolicy,
    JobManager,
    LocalEngine,
    SafetyHook,
    SafetyPolicy,
    build_background_tools,
)


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]


def _registry(policy: SafetyPolicy, **kwargs: Any) -> ToolRegistry:
    registry = ToolRegistry()
    for instance in build_background_tools(policy, **kwargs):
        registry.register(instance)
    return registry


async def _call(registry: ToolRegistry, name: str, args: dict[str, Any]) -> tuple[Any, Any]:
    result = await registry.execute(ToolCall(id="c1", name=name, arguments=json.dumps(args)))
    text = result.content.removeprefix("<tool_result>").removesuffix("</tool_result>").strip()
    return result, json.loads(text)


def _tool_call(name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id="c1", name=name, arguments=json.dumps(args, ensure_ascii=False))
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


async def _wait_finished(
    registry: ToolRegistry, job_id: str, *, timeout_s: float = 10.0
) -> tuple[str, dict[str, Any]]:
    """轮询到任务结束,汇总各次 poll 的增量输出(不假设单次拿到全部)。"""
    seen, payload, deadline = "", {}, asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        _result, payload = await _call(registry, "job_status", {"job_id": job_id})
        seen += payload["stdout"] + payload["stderr"]
        if payload["status"] != "running":
            return seen, payload
        await asyncio.sleep(0.05)
    raise AssertionError("后台任务未在时限内结束")


async def test_start_returns_job_id_and_finishes_with_output(tmp_path: Path) -> None:
    """启动立即返回 job_id;进程退出后 status 报 finished + 退出码 + 全量输出。"""
    registry = _registry(SafetyPolicy(tmp_path))
    result, payload = await _call(
        registry, "bash_bg", {"command": "python -c \"print('发条供力')\""}
    )
    assert result.is_error is False
    assert payload["tool"] == "bash_bg"
    assert payload["job_id"].startswith("bg-") and payload["pid"] > 0
    assert payload["text"].startswith("后台任务已启动")

    seen, status = await _wait_finished(registry, payload["job_id"])
    assert status["status"] == "finished"
    assert status["exit_code"] == 0
    assert "发条供力" in seen
    assert status["tool"] == "job_status" and "runtime_ms" in status


async def test_output_is_incremental_across_polls(tmp_path: Path) -> None:
    """两次 poll 之间不重叠:第一次的新增 + 第二次的新增 = 全量(增量游标推进)。"""
    registry = _registry(SafetyPolicy(tmp_path))
    _result, payload = await _call(
        registry,
        "bash_bg",
        {
            "command": (
                'python -c "import time;'
                " print('one', flush=True); time.sleep(0.6); print('two', flush=True)\""
            )
        },
    )
    job_id = payload["job_id"]
    first = ""
    deadline = asyncio.get_running_loop().time() + 5.0
    while not first and asyncio.get_running_loop().time() < deadline:
        _result, payload = await _call(registry, "job_status", {"job_id": job_id})
        first = payload["stdout"]
        if not first:
            await asyncio.sleep(0.05)
    assert "one" in first

    seen, status = await _wait_finished(registry, job_id)
    second = status["stdout"]
    assert "two" in (seen + second)  # 增量各归各,合起来覆盖两行
    assert status["status"] == "finished"


async def test_kill_terminates_and_flags(tmp_path: Path) -> None:
    """job_kill 杀整棵进程树:status 变 killed、退出码非零;幂等不报错。"""
    registry = _registry(SafetyPolicy(tmp_path))
    _result, payload = await _call(
        registry, "bash_bg", {"command": 'python -c "import time; time.sleep(60)"'}
    )
    job_id = payload["job_id"]
    _result, killed = await _call(registry, "job_kill", {"job_id": job_id})
    assert killed["tool"] == "job_kill"
    assert killed["status"] == "killed"
    assert killed["exit_code"] != 0

    _result, status = await _call(registry, "job_status", {"job_id": job_id})
    assert status["status"] == "killed"

    # 已结束的任务再 kill:幂等,报「此前结束」而不是错误
    _result, again = await _call(registry, "job_kill", {"job_id": job_id})
    assert again["status"] == "killed"


async def test_dangerous_command_is_rejected_before_spawn(tmp_path: Path) -> None:
    """危险命令在启动前即拒绝:进程零创建,没有 job_id 产生。"""
    manager = JobManager(SafetyPolicy(tmp_path))
    with pytest.raises(ValueError, match="危险命令"):
        manager.start("rm -rf everything")
    with pytest.raises(ValueError, match="绝对路径"):
        manager.start("cat C:/Windows/win.ini")


async def test_unknown_job_id_raises(tmp_path: Path) -> None:
    registry = _registry(SafetyPolicy(tmp_path))
    result = await registry.execute(
        ToolCall(id="c1", name="job_status", arguments=json.dumps({"job_id": "bg-missing"}))
    )
    assert result.is_error is True
    assert "未知的后台任务" in (result.content or "")


async def test_output_truncation_is_flagged(tmp_path: Path) -> None:
    """超上限继续读但丢弃并置 truncated:管道不堵死,「后台」不假死。"""
    registry = _registry(
        SafetyPolicy(tmp_path), command_policy=CommandPolicy(timeout_s=10.0, max_output_chars=120)
    )
    _result, payload = await _call(
        registry, "bash_bg", {"command": "python -c \"print('x' * 5000)\""}
    )
    _seen, status = await _wait_finished(registry, payload["job_id"])
    assert status["truncated"] is True
    assert len(status["stdout"]) <= 200


async def test_engine_attach_release_hooks_follow_job_lifecycle(tmp_path: Path) -> None:
    """句柄型引擎(WindowsJobEngine 形态)的 attach/release 随启动与收割成对发生。"""

    class RecordingEngine(LocalEngine):
        def __init__(self) -> None:
            self.attached: list[int] = []
            self.released: list[int] = []

        def attach(self, proc: Any) -> int:
            self.attached.append(proc.pid)
            return 42

        def release(self, handle: int) -> None:
            self.released.append(handle)

    engine = RecordingEngine()
    registry = _registry(SafetyPolicy(tmp_path), engine=engine)
    _result, payload = await _call(registry, "bash_bg", {"command": 'python -c "print(1)"'})
    assert len(engine.attached) == 1  # 启动即挂约束
    await _wait_finished(registry, payload["job_id"])
    assert engine.released == [42]  # 收割时 release,句柄不泄漏

    # kill 路径同样 release
    _result, payload = await _call(
        registry, "bash_bg", {"command": 'python -c "import time; time.sleep(60)"'}
    )
    await _call(registry, "job_kill", {"job_id": payload["job_id"]})
    assert engine.released == [42, 42]


def test_job_cap_fails_explicitly(tmp_path: Path, monkeypatch: Any) -> None:
    """活任务超上限显式报错(不静默挤掉旧任务);登记表只清已结束的记录。"""
    import mainspring_coding_tools.jobs as jobs_module

    monkeypatch.setattr(jobs_module, "_MAX_JOBS", 0)
    manager = JobManager(SafetyPolicy(tmp_path))
    with pytest.raises(ValueError, match="已达上限"):
        manager.start('python -c "print(1)"')


def test_broken_engine_fails_at_assembly(tmp_path: Path) -> None:
    """引擎形状不对装配即红,与 build_shell_tools 同口径。"""

    class Broken:
        def check_available(self) -> None:
            return None

    with pytest.raises(TypeError, match="既不提供"):
        build_background_tools(SafetyPolicy(tmp_path), engine=Broken())  # type: ignore[arg-type]


async def test_bash_bg_shares_the_approval_chain(tmp_path: Path) -> None:
    """后台启动与前台 bash 同一条 HITL 链:不因「立即返回」绕过人审。"""
    policy = SafetyPolicy(tmp_path)
    model = TestModel([_tool_call("bash_bg", {"command": 'python -c "print(1)"'}), "已转后台"])
    agent = Agent(
        name="coding",
        instructions="编码助手",
        model=model,
        tools=build_background_tools(policy),
        hooks=[SafetyHook(policy)],
    )
    runner = Runner(sink=ListSink())
    pending = await runner.run(agent, "后台跑个命令")
    assert pending.status == "pending"
    finished = await runner.approve(pending.run_id, "c1", agent)
    assert finished is not None and finished.status == "finished"

    # job_status 只读恒放行;job_kill 控制类随 approve_commands 走人审
    sink = ListSink()
    model2 = TestModel([_tool_call("job_status", {"job_id": "bg-x"}), "看过了"])
    agent2 = Agent(
        name="coding",
        instructions="编码助手",
        model=model2,
        tools=build_background_tools(policy),
        hooks=[SafetyHook(policy)],
    )
    result = await Runner(sink=sink).run(agent2, "看看后台任务")
    assert result.status == "finished"  # 查询未挂起(job 未找到只回 is_error)

    model3 = TestModel([_tool_call("job_kill", {"job_id": "bg-x"}), "已收尾"])
    agent3 = Agent(
        name="coding",
        instructions="编码助手",
        model=model3,
        tools=build_background_tools(policy),
        hooks=[SafetyHook(policy)],
    )
    pending3 = await Runner(sink=ListSink()).run(agent3, "收掉后台任务")
    assert pending3.status == "pending"
