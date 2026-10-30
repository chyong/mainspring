"""T2-2:内置权限白名单(Agent.allowed_tools + PermissionHook)。

覆盖:精确名命中 / 未命中、通配符与精确名混合、大小写确定性、空列表禁止一切、
None 零行为变化(不注入 Hook、无 hook 事件)、Runner 自动前置(越权先于业务 Hook 被拒)、
yaml 装配路径与手工构造一致(两条路径同源 build_pipeline)。
"""

from __future__ import annotations

from typing import Any

from mainspring.agent import Agent
from mainspring.config import build_agent, load_config
from mainspring.hooks import PermissionHook, build_pipeline
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import tool
from mainspring.types import (
    HookVerdict,
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    ToolCall,
    Usage,
)


class ListSink:
    """记录事件的测试 sink。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]


class CountingHook:
    """业务 Hook 探针:记录是否被考察。"""

    def __init__(self, name: str = "biz", verdict: HookVerdict | None = None) -> None:
        self.name = name
        self.verdict = verdict or HookVerdict(action="allow")
        self.pre_calls: list[ToolCall] = []

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        self.pre_calls.append(call)
        return self.verdict

    async def post_tool_use(self, call: ToolCall, result: Any, ctx: RunContext[Any]) -> None:
        return None


@tool
def read_file(path: str) -> str:
    """读文件。"""
    return f"content:{path}"


@tool
def read_meta(path: str) -> str:
    """读元信息。"""
    return f"meta:{path}"


@tool
def delete_file(path: str) -> str:
    """删除文件(危险动作)。"""
    return f"deleted:{path}"


def _call(name: str, call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments='{"path":"a.txt"}')


def _ctx() -> RunContext[Any]:
    return RunContext(run_id="r", deps=None, usage=Usage())


def _agent(hooks: list[Any], allowed: list[str] | None) -> Agent:
    return Agent(
        name="demo",
        instructions="",
        model=TestModel([]),
        tools=[read_file, read_meta, delete_file],
        hooks=hooks,
        allowed_tools=allowed,
    )


# ---------------------------------------------------------------- 单元


async def test_exact_name_allows_and_denies() -> None:
    hook = PermissionHook(["read_file"])

    allowed = await hook.pre_tool_use(_call("read_file"), _ctx())
    denied = await hook.pre_tool_use(_call("delete_file", "c2"), _ctx())

    assert allowed.action == "allow"
    assert denied.action == "deny"
    assert denied.reason is not None
    assert "delete_file" in denied.reason
    assert "read_file" in denied.reason  # 拒绝理由给出可用清单,便于模型改道


async def test_wildcard_and_exact_mix() -> None:
    hook = PermissionHook(["read_*", "delete_file"])

    assert hook.permits("read_file")
    assert hook.permits("read_meta")
    assert hook.permits("delete_file")
    assert not hook.permits("write_file")


async def test_matching_is_case_sensitive_and_deterministic() -> None:
    hook = PermissionHook(["read_file"])
    assert not hook.permits("Read_File")  # fnmatchcase:不做大小写折叠


async def test_empty_whitelist_denies_everything() -> None:
    hook = PermissionHook([])
    verdict = await hook.pre_tool_use(_call("read_file"), _ctx())
    assert verdict.action == "deny"
    assert verdict.reason is not None and "禁止一切工具" in verdict.reason
    assert hook.describe() == "(空:禁止一切工具)"


async def test_post_is_noop_for_permission_hook() -> None:
    assert (
        await PermissionHook(["read_file"]).post_tool_use(
            _call("read_file"),
            {"content": ""},
            _ctx(),  # type: ignore[arg-type]
        )
        is None
    )


def test_build_pipeline_prepends_permission_only_when_enabled() -> None:
    biz = CountingHook()

    plain = build_pipeline([biz])  # type: ignore[list-item]
    assert len(plain) == 1 and isinstance(plain.hooks[0], CountingHook)

    guarded = build_pipeline([biz], allowed_tools=["read_*"])  # type: ignore[list-item]
    assert len(guarded) == 2
    assert isinstance(guarded.hooks[0], PermissionHook)  # 白名单前置
    assert guarded.hooks[1] is biz


# ---------------------------------------------------------------- Runner 集成


def _response(text: str, *, calls: list[ToolCall] | None = None) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text, tool_calls=calls or []),
        usage=Usage(),
        finish_reason="tool_calls" if calls else "stop",
    )


async def _run_with(
    allowed: list[str] | None, calls: list[ToolCall], hooks: list[Any]
) -> tuple[ListSink, Any]:
    sink = ListSink()
    agent = _agent(hooks, allowed)
    agent.model = TestModel([_response("", calls=calls), _response("已改用允许的工具")])
    result = await Runner(sink=sink).run(agent, "干活")
    return sink, result


async def test_runner_denies_out_of_whitelist_call_with_audit_event() -> None:
    sink, result = await _run_with(["read_*"], [_call("delete_file")], [])

    assert result.status == "finished"
    assert result.message is not None and "已改用" in result.message.text_content()
    hook_events = sink.of_type("hook")
    assert len(hook_events) == 1
    payload = hook_events[0].payload
    assert payload["hook_name"] == "permission"
    assert payload["verdict"] == "deny"
    assert payload["call_id"] == "c1"
    assert "白名单" in payload["reason"]
    assert sink.of_type("tool_call")[0].payload["result"]["is_error"] is True


async def test_allowed_call_executes_normally() -> None:
    sink, _ = await _run_with(["read_*"], [_call("read_meta")], [])

    tool_event = sink.of_type("tool_call")[0]
    assert tool_event.payload["result"]["is_error"] is False
    assert "meta:a.txt" in tool_event.payload["result"]["content"]


async def test_none_whitelist_is_zero_behaviour_change() -> None:
    sink, result = await _run_with(None, [_call("delete_file")], [])

    assert result.status == "finished"
    assert sink.of_type("hook") == []  # 不注入 Hook,自然无审计事件
    assert sink.of_type("tool_call")[0].payload["result"]["is_error"] is False


async def test_permission_runs_before_business_hooks() -> None:
    biz = CountingHook("biz")
    sink, _ = await _run_with(["read_file"], [_call("delete_file")], [biz])

    # deny 短路:越权调用在进入业务策略前即被拒,业务 Hook 未被考察
    assert biz.pre_calls == []
    assert [event.payload["hook_name"] for event in sink.of_type("hook")] == ["permission"]


async def test_business_hook_still_runs_for_allowed_call() -> None:
    biz = CountingHook("biz")
    sink, _ = await _run_with(["read_*"], [_call("read_file")], [biz])

    assert [call.name for call in biz.pre_calls] == ["read_file"]
    assert [event.payload["hook_name"] for event in sink.of_type("hook")] == [
        "permission",
        "biz",
    ]


async def test_yaml_assembly_path_matches_manual_construction() -> None:
    config = load_config(
        """
model:
  provider: ollama
  model: qwen3:14b
agent:
  name: reader
  allowed_tools:
    - read_*
    - read_file
"""
    )
    agent = build_agent(config, tools=[read_file, read_meta, delete_file])
    assert agent.allowed_tools == ["read_*", "read_file"]  # yaml 声明直达运行时 Agent

    sink = ListSink()
    agent.model = TestModel([_response("", calls=[_call("delete_file")]), _response("改道")])
    await Runner(sink=sink).run(agent, "删文件")

    payload = sink.of_type("hook")[0].payload
    assert payload["hook_name"] == "permission" and payload["verdict"] == "deny"
