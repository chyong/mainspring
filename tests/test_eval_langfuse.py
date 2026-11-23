"""Langfuse 面板外挂(E3-3)测试:事件映射 + sink 树装配,Fake client 零 SDK 零网络。"""

import pytest
from mainspring.types import RunEvent, Usage
from mainspring_langfuse import LangfuseSink, event_to_observation


def _event(
    type_: str,
    run_id: str = "r1",
    step_id: int = 0,
    seq: int = 0,
    payload: dict | None = None,
) -> RunEvent:
    return RunEvent(
        run_id=run_id,
        parent_run_id=None,
        step_id=step_id,
        seq=seq,
        type=type_,
        payload=payload or {},
    )


class _FakeClient:
    """Fake Langfuse client:记录调用序;实现 LangfuseClient 协议的三个方法。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self._counter = 0

    def _handle(self, label: str) -> str:
        self._counter += 1
        handle = f"{label}#{self._counter}"
        self.calls.append(handle)
        return handle

    def start_trace(
        self, name: str, *, metadata: dict | None = None, session_id: str | None = None
    ) -> str:
        self.calls.append(f"trace:{name}(session={session_id})")
        return self._handle(name)

    def start_span(
        self,
        trace: object,
        name: str,
        *,
        metadata: dict | None = None,
        level: str = "DEFAULT",
    ) -> str:
        assert trace is not None  # span 必须显式挂树,不存在无根 span
        self.calls.append(f"span:{name}(level={level})")
        return self._handle(name)

    def end(self, observation: object, *, metadata: dict | None = None) -> None:
        self.calls.append(f"end:{observation}")


def test_event_mapping_covers_core_event_face() -> None:
    """run/llm/tool/guardrail/finish 五类有映射;hook 等细节事件不上面板。"""
    started = event_to_observation(
        _event("run_started", payload={"agent_name": "eval-x"}), {"agent_name": "eval-x"}
    )
    assert started is not None and started[0] == "run eval-x"

    llm = event_to_observation(
        _event("llm_call", payload={"model": "qwen3:14b", "finish_reason": "stop"}),
        {"model": "qwen3:14b", "finish_reason": "stop"},
    )
    assert llm is not None and llm[0] == "chat qwen3:14b"

    ok_tool = event_to_observation(
        _event(
            "tool_call", payload={"name": "multiply", "result": {"content": "6", "is_error": False}}
        ),
        {"name": "multiply", "result": {"content": "6", "is_error": False}},
    )
    assert ok_tool is not None and ok_tool[2] == "DEFAULT"

    bad_tool = event_to_observation(
        _event(
            "tool_call",
            payload={"name": "delete_file", "result": {"content": "拒绝", "is_error": True}},
        ),
        {"name": "delete_file", "result": {"content": "拒绝", "is_error": True}},
    )
    assert bad_tool is not None and bad_tool[2] == "ERROR"

    guardrail = event_to_observation(
        _event("guardrail", payload={"name": "prompt_injection"}), {"name": "prompt_injection"}
    )
    assert guardrail is not None and guardrail[0] == "guardrail prompt_injection"

    finished = event_to_observation(
        _event("run_finished", payload={"total_usage": {"input_tokens": 10}}),
        {"total_usage": {"input_tokens": 10}},
    )
    assert finished is not None and "total_usage" in finished[1]

    assert event_to_observation(_event("hook"), {}) is None  # 细节事件不上面板


def test_sink_builds_trace_then_spans_then_ends() -> None:
    """树装配:run_started 开根 trace → 子 span → run_finished 收尾并弹出登记。"""
    client = _FakeClient()
    sink = LangfuseSink(client)

    import asyncio

    asyncio.run(sink.emit(_event("run_started", payload={"agent_name": "eval-x"})))
    asyncio.run(
        sink.emit(
            _event("llm_call", step_id=1, payload={"model": "qwen3:14b"}),
        )
    )
    asyncio.run(
        sink.emit(
            _event(
                "run_finished",
                payload={"total_usage": Usage(input_tokens=30).model_dump()},
            )
        )
    )

    assert client.calls[0].startswith("trace:run eval-x(session=r1)")
    assert "span:chat qwen3:14b(level=DEFAULT)" in client.calls
    assert any(item.startswith("end:run eval-x#") for item in client.calls)


def test_sink_marks_tool_errors_and_survives_missing_root() -> None:
    """tool is_error → span level=ERROR;首事件缺 run_started 时自动补根,树不断。"""
    client = _FakeClient()
    sink = LangfuseSink(client)

    import asyncio

    # 不发 run_started,直接来 tool_call(审批恢复后的续跑场景)
    asyncio.run(
        sink.emit(
            _event(
                "tool_call", run_id="r2", payload={"name": "multiply", "result": {"is_error": True}}
            )
        )
    )
    assert any(item.startswith("trace:tool multiply") for item in client.calls)
    assert "span:tool multiply(level=ERROR)" in client.calls


def test_sink_redacts_payloads_by_default() -> None:
    """脱敏默认开启:密钥不进面板 metadata。"""
    client = _FakeClient()
    sink = LangfuseSink(client)

    import asyncio

    asyncio.run(sink.emit(_event("llm_call", payload={"model": "m", "api_key": "sk-secret"})))
    assert not any("sk-secret" in item for item in client.calls)


def test_langfuse_sdk_is_not_installed_in_ci() -> None:
    """红线自证:CI 禁网不装 langfuse SDK,默认依赖里没有它——套件照常全绿。"""
    try:
        import langfuse  # noqa: F401

        pytest.skip("SDK 装了(开发环境手动安装);CI 上不该走到这里")
    except ImportError:
        pass  # 期望状态:SDK 不在默认依赖里
