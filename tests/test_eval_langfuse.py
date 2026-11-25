"""Langfuse 面板外挂(E3-3 trace / E3-4 score)测试:Fake client + Fake SDK,零网络。"""

from __future__ import annotations

import sys
import types
from contextlib import nullcontext

import pytest
from mainspring.types import RunEvent, Usage
from mainspring_langfuse import LangfuseSink, event_to_observation
from mainspring_langfuse.sink import _SdkAdapter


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
    """Fake Langfuse client:记录调用序;实现 LangfuseClient 协议的全部方法。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.scores: list[dict] = []
        self.flush_count = 0
        self.close_count = 0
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

    def trace_id(self, observation: object) -> str:
        return f"tid-{observation}"

    def create_score(
        self,
        *,
        name: str,
        value: float | str,
        trace_id: str,
        data_type: str = "NUMERIC",
        comment: str | None = None,
        score_id: str | None = None,
    ) -> None:
        self.scores.append(
            {
                "name": name,
                "value": value,
                "trace_id": trace_id,
                "data_type": data_type,
                "comment": comment,
                "score_id": score_id,
            }
        )

    def flush(self) -> None:
        self.flush_count += 1

    def close(self) -> None:
        self.close_count += 1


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


def test_trace_id_survives_run_finish_and_is_readable_as_snapshot() -> None:
    """trace_id 出口:run_finished 清活跃句柄但留档,写分/反哺都拿得到。"""
    client = _FakeClient()
    sink = LangfuseSink(client)

    import asyncio

    asyncio.run(sink.emit(_event("run_started", payload={"agent_name": "eval-x"})))
    asyncio.run(sink.emit(_event("run_finished")))

    assert sink.trace_id_for_run("r1") == "tid-run eval-x#1"
    assert sink.trace_ids == {"r1": "tid-run eval-x#1"}
    snapshot = sink.trace_ids
    snapshot["r1"] = "tampered"
    assert sink.trace_id_for_run("r1") == "tid-run eval-x#1"  # 快照是拷贝


def test_score_run_writes_to_trace_with_idempotent_id() -> None:
    """写分:带 trace_id / 类型 / 理由,score_id 默认幂等键,可显式覆盖。"""
    client = _FakeClient()
    sink = LangfuseSink(client)

    import asyncio

    asyncio.run(sink.emit(_event("run_started")))

    sid = sink.score_run(
        "r1", name="judge_quality", value=4, comment="步骤正确", score_id="calc_chain:judge"
    )
    assert sid == "calc_chain:judge"
    assert client.scores == [
        {
            "name": "judge_quality",
            "value": 4,
            "trace_id": "tid-run agent#1",
            "data_type": "NUMERIC",
            "comment": "步骤正确",
            "score_id": "calc_chain:judge",
        }
    ]

    sink.score_run("r1", name="pass_k", value=0, data_type="BOOLEAN")
    assert client.scores[1]["score_id"] == "r1:pass_k"


def test_score_run_without_trace_id_raises_instead_of_silently_dropping() -> None:
    """没有 trace 就写分是假绿:显式报错,不静默丢帧。"""
    with pytest.raises(LookupError, match="没有 Langfuse trace_id"):
        LangfuseSink(_FakeClient()).score_run("r9", name="judge_quality", value=1)


def test_flush_and_context_manager_close_sdk() -> None:
    """短脚本收尾:显式 flush 与 with 退出都先 flush 再 close。"""
    client = _FakeClient()
    sink = LangfuseSink(client)
    sink.flush()
    assert client.flush_count == 1 and client.close_count == 0

    with LangfuseSink(client) as managed:
        managed.flush()
    assert client.flush_count == 3 and client.close_count == 1


class _FakeObservation:
    def __init__(self, name: str, trace_id: str) -> None:
        self.name = name
        self.trace_id = trace_id
        self.updates: list[dict] = []
        self.ended = False
        self.children: list[_FakeObservation] = []
        self.start_kwargs: dict = {}

    def start_observation(self, *, name: str, **kwargs: object) -> _FakeObservation:
        child = _FakeObservation(name, self.trace_id)
        child.start_kwargs = dict(kwargs)
        self.children.append(child)
        return child

    def update(self, **kwargs: object) -> None:
        self.updates.append(dict(kwargs))

    def end(self) -> None:
        self.ended = True


class _FakeSdk:
    def __init__(self) -> None:
        self.roots: list[_FakeObservation] = []
        self.scores: list[dict] = []
        self.flush_count = 0
        self.shutdown_count = 0

    def start_observation(
        self, *, name: str, trace_context: dict, **kwargs: object
    ) -> _FakeObservation:
        root = _FakeObservation(name, trace_context["trace_id"])
        self.roots.append(root)
        return root

    def create_score(self, **kwargs: object) -> None:
        self.scores.append(dict(kwargs))

    def flush(self) -> None:
        self.flush_count += 1

    def shutdown(self) -> None:
        self.shutdown_count += 1


@pytest.fixture
def fake_sdk_module(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Fake langfuse 模块:CI 没有 SDK 也能回归 v4/v5 适配器的精确调用。"""
    propagated: list[dict] = []

    def propagate_attributes(**kwargs: object) -> object:
        propagated.append(dict(kwargs))
        return nullcontext()

    langfuse_mod = types.ModuleType("langfuse")
    langfuse_mod.propagate_attributes = propagate_attributes
    types_mod = types.ModuleType("langfuse.types")
    types_mod.TraceContext = dict
    monkeypatch.setitem(sys.modules, "langfuse", langfuse_mod)
    monkeypatch.setitem(sys.modules, "langfuse.types", types_mod)
    return propagated


def test_sdk_adapter_uses_observation_api_and_injects_trace_id(
    fake_sdk_module: list[dict],
) -> None:
    """v4/v5 适配器:start_observation + propagate_attributes + 自造 trace_context。"""
    sdk = _FakeSdk()
    adapter = _SdkAdapter(sdk)

    root = adapter.start_trace("run x", metadata={"step_id": 0, "nil": None}, session_id="run-1")
    span = adapter.start_span(root, "chat m", metadata={"model": "m"}, level="ERROR")
    adapter.end(span, metadata={"level": "WARNING", "finish_reason": "stop"})
    adapter.end(root)

    assert len(sdk.roots) == 1 and len(root.children) == 1
    assert len(root.trace_id) == 32 and span.trace_id == root.trace_id
    assert fake_sdk_module == [{"session_id": "run-1"}, {"session_id": "run-1"}]
    assert span.start_kwargs["level"] == "ERROR"  # level 建 span 时就带上,不靠事后 update
    assert span.updates == [{"level": "WARNING"}, {"metadata": {"finish_reason": "stop"}}]
    assert span.ended and root.ended


def test_sdk_adapter_score_flush_and_shutdown(fake_sdk_module: list[dict]) -> None:
    """写分与生命周期走 SDK v4/v5 不变的接口,关停优先 shutdown()。"""
    sdk = _FakeSdk()
    adapter = _SdkAdapter(sdk)
    root = adapter.start_trace("run x")

    adapter.create_score(
        name="judge_quality", value=5, trace_id=adapter.trace_id(root), score_id="s1"
    )
    adapter.flush()
    adapter.close()

    assert sdk.scores[0]["trace_id"] == root.trace_id
    assert sdk.scores[0]["score_id"] == "s1"
    assert sdk.flush_count == 1 and sdk.shutdown_count == 1


def test_langfuse_sdk_is_not_installed_in_ci() -> None:
    """红线自证:默认依赖里没有 langfuse SDK——CI 禁网不装,套件照常全绿。"""
    try:
        import langfuse  # noqa: F401

        pytest.skip("SDK 装了(开发环境手动安装);CI 上不该走到这里")
    except ImportError:
        pass  # 期望状态:SDK 不在默认依赖里
