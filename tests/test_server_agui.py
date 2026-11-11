"""T11-2:AG-UI 事件适配器验收(ADR-016)。

快照断言锁定 wire 形状(协议升级必须过快照,纪律同 persona 快照);
乱序注入用例钉死 (step_id, seq) 稳定排序的协议硬约束。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from mainspring.types import RunEvent
from mainspring_server.agui import AguiEncoder, encode_run

ROOT = Path(__file__).resolve().parents[1]


def _ev(step: int, seq: int, kind: str, run_id: str = "r1", **payload: Any) -> RunEvent:
    return RunEvent(run_id=run_id, step_id=step, seq=seq, type=kind, payload=payload)  # type: ignore[arg-type]


def _types(events: list[dict[str, Any]]) -> list[str]:
    return [item["type"] for item in events]


# ---------------------------------------------------------------- 逐类型快照


def test_snapshot_lifecycle_and_text_stream() -> None:
    events = [
        _ev(0, 0, "run_started", agent_name="coder"),
        _ev(1, 0, "llm_delta", delta={"type": "text", "text": "第"}),
        _ev(1, 1, "llm_delta", delta={"type": "text", "text": "一"}),
        _ev(1, 2, "llm_delta", delta={"type": "finish", "finish_reason": "stop"}),
        _ev(1, 3, "run_finished", total_usage={"input_tokens": 5}, finish_reason="stop"),
    ]
    assert encode_run(events, thread_id="th1") == [
        {"type": "RUN_STARTED", "threadId": "th1", "runId": "r1", "protocolVersion": "1.0"},
        {"type": "TEXT_MESSAGE_START", "messageId": "r1-msg-1", "role": "assistant"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "r1-msg-1", "delta": "第"},
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": "r1-msg-1", "delta": "一"},
        {"type": "TEXT_MESSAGE_END", "messageId": "r1-msg-1"},
        {
            "type": "RUN_FINISHED",
            "threadId": "th1",
            "runId": "r1",
            "result": "stop",
            "usage": {"input_tokens": 5},
        },
    ]


def test_snapshot_streaming_tool_call_with_args_then_backfill() -> None:
    """流式动线:START 只发一次,args 增量直传,回填补 END+RESULT。"""
    events = [
        _ev(
            1,
            0,
            "llm_delta",
            delta={"type": "tool_call", "tool_call": {"index": 0, "id": "c1", "name": "read_file"}},
        ),
        _ev(
            1,
            1,
            "llm_delta",
            delta={"type": "tool_call", "tool_call": {"index": 0, "arguments": '{"path":'}},
        ),
        _ev(
            1,
            2,
            "llm_delta",
            delta={"type": "tool_call", "tool_call": {"index": 0, "arguments": ' "a.py"}'}},
        ),
        _ev(1, 3, "llm_delta", delta={"type": "finish", "finish_reason": "tool_calls"}),
        _ev(
            1,
            4,
            "tool_call",
            call_id="c1",
            name="read_file",
            result={"call_id": "c1", "content": "内容", "is_error": False},
        ),
    ]
    assert encode_run(events, thread_id="th") == [
        {"type": "TOOL_CALL_START", "toolCallId": "c1", "toolCallName": "read_file"},
        {"type": "TOOL_CALL_ARGS", "toolCallId": "c1", "delta": '{"path":'},
        {"type": "TOOL_CALL_ARGS", "toolCallId": "c1", "delta": ' "a.py"}'},
        {"type": "TOOL_CALL_END", "toolCallId": "c1"},
        {
            "type": "TOOL_CALL_RESULT",
            "toolCallId": "c1",
            "content": "内容",
            "role": "tool",
            "isError": False,
        },
    ]


def test_snapshot_non_stream_backfill_emits_no_args() -> None:
    """非流式:无模型流,回填补 START 但 ARGS 缺省(ADR-016 第 4 条,不伪造)。"""
    events = [
        _ev(
            1,
            0,
            "tool_call",
            call_id="c9",
            name="edit_file",
            result={"call_id": "c9", "content": "diff...", "is_error": False},
        )
    ]
    assert encode_run(events, thread_id="th") == [
        {"type": "TOOL_CALL_START", "toolCallId": "c9", "toolCallName": "edit_file"},
        {"type": "TOOL_CALL_END", "toolCallId": "c9"},
        {
            "type": "TOOL_CALL_RESULT",
            "toolCallId": "c9",
            "content": "diff...",
            "role": "tool",
            "isError": False,
        },
    ]


def test_snapshot_approval_and_error_paths() -> None:
    events = [
        _ev(1, 0, "approval_pending", call_id="c2", reason="写文件需审批"),
        _ev(1, 1, "approval_resolved", call_id="c2", decision="deny", reason="改道"),
        _ev(2, 0, "run_failed", exception_type="ModelAPIError", message_redacted="脱敏消息"),
    ]
    assert encode_run(events, thread_id="th") == [
        {
            "type": "CUSTOM",
            "name": "mainspring.approval_pending",
            "value": {"call_id": "c2", "reason": "写文件需审批"},
        },
        {
            "type": "CUSTOM",
            "name": "mainspring.approval_resolved",
            "value": {"call_id": "c2", "decision": "deny", "reason": "改道"},
        },
        {"type": "RUN_ERROR", "message": "脱敏消息", "code": "ModelAPIError"},
    ]


def test_snapshot_tool_result_carries_is_error_extension() -> None:
    """is_error 经扩展字段 isError 透出(T12-2 错误卡片数据源,ADR-016 扩展注记)。"""
    events = [
        _ev(
            1,
            0,
            "tool_call",
            call_id="ce",
            name="bash",
            result={"call_id": "ce", "content": "工具执行失败:boom", "is_error": True},
        )
    ]
    assert encode_run(events, thread_id="th") == [
        {"type": "TOOL_CALL_START", "toolCallId": "ce", "toolCallName": "bash"},
        {"type": "TOOL_CALL_END", "toolCallId": "ce"},
        {
            "type": "TOOL_CALL_RESULT",
            "toolCallId": "ce",
            "content": "工具执行失败:boom",
            "role": "tool",
            "isError": True,
        },
    ]


def test_snapshot_audit_only_events_map_to_empty() -> None:
    """审计面事件不进前端协议(ADR-016 映射表)。"""
    events = [
        _ev(1, 0, "llm_call", model="m", usage={}, attempts=1, finish_reason="stop"),
        _ev(1, 1, "hook", hook_name="h", verdict="allow"),
        _ev(1, 2, "guardrail", guardrail_name="g", verdict="deny"),
        _ev(1, 3, "model_fallback", from_model="a", to_model="b", error_type="x", reason="y"),
        _ev(1, 4, "context_compact", before_tokens=1, after_tokens=2),
        _ev(1, 5, "llm_delta", delta={"type": "thinking", "thinking": "不要展示"}),
        _ev(1, 6, "llm_delta", delta={"type": "usage", "usage": {}}),
    ]
    assert encode_run(events, thread_id="th") == []


def test_unmapped_event_type_fails_closed() -> None:
    encoder = AguiEncoder(thread_id="th", run_id="r1")
    event = _ev(1, 0, "hook", hook_name="h", verdict="allow")
    del event  # 占位:直接构造未覆盖类型需绕过 Literal,用 monkeypatch 注入
    import mainspring_server.agui as agui

    original = agui._AUDIT_ONLY
    try:
        agui._AUDIT_ONLY = frozenset()  # hook 顿时"无映射"
        with pytest.raises(ValueError, match="AG-UI 映射未覆盖"):
            encoder.encode(_ev(1, 0, "hook", hook_name="h", verdict="allow"))
    finally:
        agui._AUDIT_ONLY = original


# ------------------------------------------------------------ 定序硬约束


def test_out_of_order_input_is_stably_sorted() -> None:
    """乱序注入:输出严格按 (step_id, seq);同键按输入序(挂起重排口径)。"""
    events = [
        _ev(2, 0, "run_failed", exception_type="X", message_redacted="m"),
        _ev(0, 0, "run_started", agent_name="a"),
        _ev(1, 3, "run_finished", finish_reason="stop"),
        _ev(1, 1, "llm_delta", delta={"type": "text", "text": "B"}),
        _ev(1, 0, "llm_delta", delta={"type": "text", "text": "A"}),
        _ev(1, 2, "approval_pending", call_id="c"),
        _ev(1, 2, "approval_resolved", call_id="c"),  # 同键重复:seq 挂起重排会撞
    ]
    out = encode_run(events, thread_id="th")
    assert _types(out) == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",  # A 先于 B
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",  # approval_pending 收口当前消息(挂起边界)
        "CUSTOM",  # 同 (1,2):输入序 pending → resolved
        "CUSTOM",
        "RUN_FINISHED",
        "RUN_ERROR",
    ]
    assert out[2]["delta"] == "A" and out[3]["delta"] == "B"
    assert out[5]["name"] == "mainspring.approval_pending"
    assert out[6]["name"] == "mainspring.approval_resolved"


def test_encoder_is_reusable_across_messages() -> None:
    """messageId 确定性序号:跨步多消息单调递增,框架不串。"""
    encoder = AguiEncoder(thread_id="th", run_id="r1")
    first = encoder.encode(_ev(1, 0, "llm_delta", delta={"type": "text", "text": "一"}))
    encoder.encode(_ev(1, 1, "llm_delta", delta={"type": "finish", "finish_reason": "stop"}))
    second = encoder.encode(_ev(2, 0, "llm_delta", delta={"type": "text", "text": "二"}))
    assert first[0]["messageId"] == "r1-msg-1" and second[0]["messageId"] == "r1-msg-2"


def test_message_ids_unique_across_runs() -> None:
    """回归:两次交互各自从 msg-1 起计,前端按 id 匹配会把第二轮 delta 追加进
    第一轮气泡(实测 bug)。messageId 以 run_id 为命名空间,跨 run 必不撞。"""
    first = encode_run(
        [
            _ev(1, 0, "llm_delta", run_id="run-a", delta={"type": "text", "text": "第一次回答"}),
            _ev(1, 1, "run_finished", run_id="run-a", finish_reason="stop"),
        ],
        thread_id="th",
    )
    second = encode_run(
        [
            _ev(1, 0, "llm_delta", run_id="run-b", delta={"type": "text", "text": "第二次回答"}),
            _ev(1, 1, "run_finished", run_id="run-b", finish_reason="stop"),
        ],
        thread_id="th",  # 同会话 thread:两次交互的常态
    )
    first_ids = {e["messageId"] for e in first if "messageId" in e}
    second_ids = {e["messageId"] for e in second if "messageId" in e}
    assert first_ids == {"run-a-msg-1"} and second_ids == {"run-b-msg-1"}
    assert first_ids.isdisjoint(second_ids)


# ------------------------------------------------------------ mypy shim 守卫


def _apps_imported_mainspring_modules() -> set[str]:
    """apps 实际 import 的 mainspring 子模块清单(静态扫描,不执行)。"""
    modules: set[str] = set()

    def _is_mainspring(module: str) -> bool:
        return module == "mainspring" or module.startswith("mainspring.")

    # 口径 = mypy strict 的扫描范围(pyproject files:core + apps/mainspring-server);
    # apps/web 是 Node 目录,其下 Python 脚本(如前端 fixtures 录制)不入门禁,
    # 静态扫描随之排除,否则守卫会比 mypy 更严造成假红(T12-2)
    for path in (ROOT / "apps" / "mainspring-server").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names if _is_mainspring(alias.name))
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.level == 0
                and _is_mainspring(node.module)
            ):
                modules.add(node.module)
    return modules


def test_mypy_shim_covers_apps_imports() -> None:
    """shim 覆盖 ⊇ apps 实际 import 的 mainspring 子模块:漏一个,mypy 就会在
    新文件上报 import-not-found——守卫把发现点从「mypy 红屏」提前到「定向红」。
    """
    shim_root = ROOT / "tools" / "mypy-shim" / "mainspring"
    shimmed = {path.stem for path in shim_root.glob("*.py") if path.stem != "__init__"} | {
        ""
    }  # 顶层包 __init__ 覆盖裸 import mainspring
    for module in _apps_imported_mainspring_modules():
        assert module.removeprefix("mainspring.") in shimmed, (
            f"mypy shim 缺 {module},补 tools/mypy-shim 重导出"
        )


def test_shim_declares_runtime_forbidden() -> None:
    """shim 只供 mypy:文档注释声明运行时禁 import,守卫防误当真包用。"""
    head = (ROOT / "tools" / "mypy-shim" / "mainspring" / "types.py").read_text(encoding="utf-8")
    assert "仅供 mypy" in head and "运行时禁止 import" in head
