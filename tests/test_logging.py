"""T21:运维日志面 —— 事件桥接、静默分支留痕、命名空间配置。

守护三条不变量:

1. **事件是唯一事实源**:日志只读投影 ``RunEvent``,不新增事件类型、不改 sink 契约;
   自检用例遍历 ``RunEventType`` 全部枚举,新增类型漏了分级即红。
2. **零泄密**:prompt 正文 / 工具结果正文 / 工具参数 / 逐 token delta 不进日志,
   payload 键按白名单放行,未知键 fail-closed 丢弃;``result`` 只报规模与状态。
3. **热路径零开销**:``llm_delta`` 与级别不足时在格式化之前短路。

另外覆盖非事件埋点(Hook / 护栏 / 计数器降级 / 模型请求)与 apps 层静默分支,
以及 ``configure_logging`` 的幂等与「不动 root」。
"""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Iterator
from typing import Any, get_args

import pytest
from mainspring.agent import Agent
from mainspring.errors import AgentRunError, MainspringError
from mainspring.guardrails import GuardrailPipeline, InputGuardrail
from mainspring.hooks import HookPipeline, HookVerdict
from mainspring.logconf import _SAFE_FIELDS, configure_logging, log_event, run_prefix
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.tool import tool
from mainspring.types import (
    Message,
    ModelResponse,
    RunContext,
    RunEvent,
    RunEventType,
    ToolCall,
    ToolResult,
    Usage,
)


class ListSink:
    """只收事件的测试 sink(零控制台输出)。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)


@pytest.fixture(autouse=True)
def _restore_namespace() -> Iterator[None]:
    """configure_logging 改的是全局 logger 状态,每个用例后恢复,不污染其它测试。"""
    ns = logging.getLogger("mainspring")
    handlers = list(ns.handlers)
    level = ns.level
    propagate = ns.propagate
    yield
    ns.handlers[:] = handlers
    ns.setLevel(level)
    ns.propagate = propagate


def _event(event_type: RunEventType, payload: dict[str, Any] | None = None) -> RunEvent:
    return RunEvent(
        run_id="run_t21",
        step_id=2,
        seq=7,
        type=event_type,
        payload=payload or {},
    )


# ------------------------------------------------------------------ 配置面


def test_run_prefix_carries_correlation_keys() -> None:
    assert run_prefix("run_1") == "[run=run_1]"
    assert run_prefix("run_1", 3) == "[run=run_1 step=3]"


def test_configure_logging_is_idempotent_and_does_not_touch_root() -> None:
    ns = logging.getLogger("mainspring")
    root_handlers = list(logging.getLogger().handlers)
    first = io.StringIO()
    configure_logging("DEBUG", stream=first)
    assert ns.level == logging.DEBUG
    assert ns.propagate is False
    assert len(ns.handlers) == 1
    assert logging.getLogger().handlers == root_handlers

    logging.getLogger("mainspring.events").info("hello %s", "world")
    assert "INFO" in first.getvalue() and "hello world" in first.getvalue()

    # 重复调用只换 stream,不叠加 handler;不传 stream 也不新建
    second = io.StringIO()
    configure_logging(logging.WARNING, stream=second)
    configure_logging(logging.WARNING)
    assert len(ns.handlers) == 1
    assert ns.level == logging.WARNING
    logging.getLogger("mainspring.events").warning("again")
    assert "again" in second.getvalue()
    assert "again" not in first.getvalue()


# ------------------------------------------------------------------ 事件桥接


def test_every_event_type_has_a_logging_decision(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """新增 RunEventType 忘了分级就会在这里红(项目「手写名单必然漂移」的防线)。"""
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        for event_type in get_args(RunEventType):
            caplog.clear()
            log_event(_event(event_type, {"verdict": "allow"}))
            records = caplog.records
            if event_type == "llm_delta":
                assert records == [], "逐 token 事件进日志会刷屏并拖慢循环"
                continue
            assert len(records) == 1, f"{event_type} 未产生日志"
            if event_type == "run_failed":
                assert records[0].levelno == logging.ERROR
            elif event_type in {"model_fallback", "guardrail", "approval_pending"}:
                assert records[0].levelno == logging.WARNING
            else:
                assert records[0].levelno == logging.INFO


def test_hook_verdict_raises_non_allow_to_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        for verdict, expected in [
            ("allow", logging.INFO),
            ("deny", logging.WARNING),
            ("require_approval", logging.WARNING),
            (None, logging.INFO),
        ]:
            caplog.clear()
            payload = {} if verdict is None else {"verdict": verdict}
            log_event(_event("hook", payload))
            assert caplog.records[0].levelno == expected


def test_log_event_short_circuits_when_level_is_disabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger = logging.getLogger("mainspring.events")
    logger.setLevel(logging.ERROR)
    try:
        with caplog.at_level(logging.DEBUG, logger="mainspring"):
            log_event(_event("llm_call", {"model": "x"}))
            assert caplog.records == []
    finally:
        logger.setLevel(logging.NOTSET)


def test_log_event_projects_metadata_only(caplog: pytest.LogCaptureFixture) -> None:
    """白名单 fail-closed:正文、参数、密钥一律不进日志;result 只报规模。"""
    payload = {
        "model": "gpt-demo",
        "usage": {"input_tokens": 12, "output_tokens": 3},
        "reason": "第一行\n第二行",
        "result": {
            "content": "TOOL_RESULT_SECRET_BODY",
            "is_error": True,
            "untrusted": True,
            "arguments": "TOOL_ARG_SECRET",
        },
        "prompt": "PROMPT_SECRET",
        "content": "RAW_CONTENT_SECRET",
        "arguments": "ARG_SECRET",
        "api_key": "sk-this-must-not-appear",
    }
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        log_event(_event("tool_call", payload))
    line = caplog.records[0].getMessage()

    assert "[run=run_t21 step=2]" in line and "tool_call seq=7" in line
    assert "model=gpt-demo" in line and "input_tokens" in line
    assert "第一行\\n第二行" in line, "日志行不能被真实换行打断"
    assert "result=(is_error=True,untrusted=True,content_len=23)" in line
    for secret in (
        "TOOL_RESULT_SECRET_BODY",
        "TOOL_ARG_SECRET",
        "PROMPT_SECRET",
        "RAW_CONTENT_SECRET",
        "ARG_SECRET",
        "sk-this-must-not-appear",
    ):
        assert secret not in line, f"{secret} 泄进日志"


def test_log_event_clips_long_values_and_whole_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = {
        "reason": "A" * 300,
        "model": "B" * 300,
        "hook_name": "C" * 300,
        "guardrail_name": "D" * 300,
    }
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        log_event(_event("hook", payload))
    line = caplog.records[0].getMessage()
    assert "A" * 161 not in line, "单值未截断"
    assert len(line) <= 601 and line.endswith("…"), "整行未截断"


def test_log_event_handles_non_dict_result(caplog: pytest.LogCaptureFixture) -> None:
    """result 不是 dict 时按普通标量投影,不炸日志。"""
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        log_event(_event("tool_call", {"result": "plain", "call_id": "c1"}))
    line = caplog.records[0].getMessage()
    assert "result=plain" in line and "call_id=c1" in line


def test_known_payload_keys_are_registered() -> None:
    """改了 emit payload 的键名却忘了登记白名单 → 日志里悄悄少字段,这里会红。"""
    known = {
        "agent_name",
        "after_tokens",
        "attempt",
        "attempts",
        "before_tokens",
        "call_id",
        "context_window",
        "decision",
        "error_type",
        "exception_type",
        "finish_reason",
        "from_model",
        "guardrail_name",
        "hook_name",
        "message_redacted",
        "model",
        "name",
        "phase",
        "reason",
        "result",
        "resumed",
        "strategy",
        "summarized_messages",
        "threshold",
        "to_model",
        "truncated_tool_results",
        "usage",
        "verdict",
    }
    assert known <= _SAFE_FIELDS, f"未登记的 payload 键:{sorted(known - _SAFE_FIELDS)}"


# ------------------------------------------------------------------ 端到端


def _text_response(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(),
        finish_reason="stop",
    )


def _tool_response() -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[ToolCall(id="c1", name="echo", arguments='{"text": "hi"}')],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


@tool(description="回显文本")
def echo(text: str) -> str:
    return f"TOOL_RESULT_SECRET::{text}"


async def test_runner_logs_model_and_tool_nodes(caplog: pytest.LogCaptureFixture) -> None:
    """四类关键节点里的模型 / 工具:_EventEmitter.emit 桥接真的接上了。"""
    model = TestModel([_tool_response(), _text_response("done")])
    agent = Agent(name="demo", instructions="x", model=model, tools=[echo])
    with caplog.at_level(logging.DEBUG, logger="mainspring"):
        result = await Runner(sink=ListSink()).run(agent, "go")

    lines = [record.getMessage() for record in caplog.records]
    assert result.finish_reason == "stop"
    assert any("模型请求开始" in line and "messages=" in line for line in lines)
    assert any("模型请求完成" in line and "elapsed=" in line for line in lines)
    assert any("llm_call" in line and "model=" in line for line in lines)
    assert any("tool_call" in line and "content_len=" in line for line in lines)
    assert any("run_finished" in line for line in lines)
    assert not any("TOOL_RESULT_SECRET" in line for line in lines), "工具结果正文泄进日志"


async def test_model_failure_is_logged_with_elapsed(caplog: pytest.LogCaptureFixture) -> None:
    model = TestModel([AgentRunError("配额用尽")])
    agent = Agent(name="demo", instructions="x", model=model)
    with caplog.at_level(logging.DEBUG, logger="mainspring"), pytest.raises(AgentRunError):
        await Runner(sink=ListSink()).run(agent, "go")
    lines = [record.getMessage() for record in caplog.records]
    assert any("模型请求失败" in line and "AgentRunError" in line for line in lines)
    assert any("elapsed=" in line for line in lines)
    assert any(record.levelno == logging.ERROR for record in caplog.records), (
        "run_failed 应抬到 ERROR"
    )


async def test_non_agent_failure_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """except Exception 分支里「不是 AgentRunError」的路径也要留痕。"""
    model = TestModel([RuntimeError("上游炸了")])
    agent = Agent(name="demo", instructions="x", model=model)
    with caplog.at_level(logging.DEBUG, logger="mainspring"), pytest.raises(RuntimeError):
        await Runner(sink=ListSink()).run(agent, "go")
    assert any(
        "模型请求失败" in record.getMessage() and "RuntimeError" in record.getMessage()
        for record in caplog.records
    )


# ------------------------------------------------------------------ 静默分支


class BrokenHook:
    name = "broken"

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        raise RuntimeError("pre 崩了")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        raise RuntimeError("post 崩了")


def _ctx() -> RunContext[Any]:
    return RunContext(run_id="run_hook", deps=None, usage=Usage(), step_id=4)


def _call() -> ToolCall:
    return ToolCall(id="c9", name="echo", arguments="{}")


async def test_hook_failures_are_no_longer_silent(caplog: pytest.LogCaptureFixture) -> None:
    pipeline = HookPipeline([BrokenHook()])
    with caplog.at_level(logging.WARNING, logger="mainspring"):
        decision = await pipeline.pre(_call(), _ctx())
        await pipeline.post(_call(), ToolResult(call_id="c9", content="ok"), _ctx())
    assert decision.denied
    lines = [record.getMessage() for record in caplog.records]
    assert any(
        "[run=run_hook step=4]" in line
        and "hook 执行失败" in line
        and "broken" in line
        and "RuntimeError" in line
        for line in lines
    )
    assert any("post hook 失败" in line and "c9" in line for line in lines)


class BrokenGuardrail(InputGuardrail):
    name = "broken-guard"

    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict:
        raise RuntimeError("护栏崩了")


async def test_guardrail_failure_is_no_longer_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="mainspring"):
        outcome = await GuardrailPipeline([BrokenGuardrail()]).check_input("hi", _ctx())
    assert not outcome.allowed
    assert any(
        "[run=run_hook step=4]" in record.getMessage()
        and "broken-guard" in record.getMessage()
        and "phase=input" in record.getMessage()
        for record in caplog.records
    )


def test_token_counter_downgrade_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import mainspring.tokens as tokens_module

    def boom(encoding: str) -> Any:
        raise MainspringError("缺少可选依赖 tiktoken")

    monkeypatch.setattr(tokens_module, "_load_encoder", boom)
    with caplog.at_level(logging.WARNING, logger="mainspring"):
        counter = tokens_module.default_counter()
    assert isinstance(counter, tokens_module.CharEstimateCounter)
    assert any("降级为字符估算" in record.getMessage() for record in caplog.records)


async def test_approval_log_missing_record_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from mainspring_server.approvals import ApprovalLog

    log = ApprovalLog()
    with caplog.at_level(logging.WARNING, logger="mainspring"):
        assert await log.record_resolved("run_t21", "c404", "approve", "") is False
    assert any(
        "审批裁决未登记" in record.getMessage() and "c404" in record.getMessage()
        for record in caplog.records
    )


# ------------------------------------------------------------------ CLI 开关


def test_server_main_configures_logging_from_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 装配入口模块级注入 sandbox 引擎:外挂缺席即跳过本用例(extras-isolation 矩阵)
    pytest.importorskip("mainspring_sandbox")
    import mainspring_server.__main__ as entry

    levels: list[str] = []

    async def fake_serve(args: Any) -> None:
        return None

    monkeypatch.setattr(entry, "configure_logging", lambda level: levels.append(level))
    monkeypatch.setattr(entry, "_serve", fake_serve)
    monkeypatch.setattr(sys, "argv", ["mainspring_server", "--log-level", "debug"])
    entry.main()
    assert levels == ["DEBUG"]
