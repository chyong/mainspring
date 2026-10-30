"""T1-1:统一词汇表序列化 roundtrip + 强校验 + finish_reason 映射对照用例。"""

from datetime import timedelta

import pytest
from mainspring.types import (
    HookVerdict,
    ImagePart,
    Message,
    ModelResponse,
    PendingCall,
    RunConfig,
    RunContext,
    RunEvent,
    RunSnapshot,
    TextPart,
    ToolCall,
    ToolResult,
    ToolSpec,
    Usage,
    model_to_run_finish_reason,
)
from pydantic import ValidationError


def test_message_roundtrip_with_parts() -> None:
    message = Message(
        id="run-1-0",
        role="user",
        content=[
            TextPart(text="看这张图"),
            ImagePart(url="https://example.com/a.png", media_type="image/png"),
        ],
        thinking="内部推理",
        thinking_signature="sig-1",
    )
    restored = Message.model_validate_json(message.model_dump_json())
    assert restored == message
    assert restored.text_content() == "看这张图"


def test_part_discriminated_union_rejects_unknown_type() -> None:
    with pytest.raises(ValidationError):
        Message(role="user", content=[{"type": "audio", "data": "xx"}])  # type: ignore[list-item]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({}, "url 或 data 之一"),
        ({"url": "https://a", "data": "AAA"}, "互斥"),
        ({"data": "AAA"}, "media_type"),
    ],
)
def test_image_part_validation(kwargs: dict[str, str], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        ImagePart(**kwargs)


def test_image_part_base64_requires_media_type_and_passes_when_given() -> None:
    part = ImagePart(data="AAA", media_type="image/jpeg")
    assert part.type == "image"
    assert part.url is None


def test_message_text_content_plain_string() -> None:
    assert Message(role="assistant", content="hi").text_content() == "hi"


def test_usage_merge_and_budget_tokens() -> None:
    a = Usage(input_tokens=10, output_tokens=5, cache_creation_tokens=2, cache_read_tokens=3)
    b = Usage(input_tokens=1, output_tokens=1, reasoning_tokens=4)
    merged = a.merge(b)
    assert merged.input_tokens == 11
    assert merged.reasoning_tokens == 4
    # 预算口径 = input + output + cache_creation + cache_read,reasoning 不另计
    assert merged.budget_tokens == 11 + 6 + 2 + 3


def test_usage_serialization_roundtrip() -> None:
    usage = Usage(
        input_tokens=1,
        output_tokens=2,
        cache_creation_tokens=3,
        cache_read_tokens=4,
        reasoning_tokens=5,
    )
    assert Usage.model_validate_json(usage.model_dump_json()) == usage


def test_tool_three_piece_roundtrip() -> None:
    spec = ToolSpec(
        name="get_weather",
        description="查询天气",
        parameters={"type": "object", "properties": {"city": {"type": "string"}}},
    )
    call = ToolCall(id="call-1", name="get_weather", arguments='{"city": "上海"}')
    result = ToolResult(
        call_id="call-1",
        content="晴",
        is_error=False,
        untrusted=True,
        handle="h-1",
    )
    assert ToolSpec.model_validate_json(spec.model_dump_json()) == spec
    assert ToolCall.model_validate_json(call.model_dump_json()) == call
    assert ToolResult.model_validate_json(result.model_dump_json()) == result


def test_model_response_rejects_unknown_finish_reason() -> None:
    with pytest.raises(ValidationError):
        ModelResponse(
            message=Message(role="assistant", content="x"),
            usage=Usage(),
            finish_reason="weird",  # type: ignore[arg-type]
        )


def test_run_event_validation_and_defaults() -> None:
    event = RunEvent(run_id="r1", step_id=1, seq=0, type="run_started", payload={"agent_name": "a"})
    assert event.schema_version == 1
    assert event.parent_run_id is None
    assert event.ts > 0
    restored = RunEvent.model_validate_json(event.model_dump_json())
    assert restored == event
    with pytest.raises(ValidationError):
        RunEvent(run_id="r1", step_id=1, seq=0, type="unknown", payload={})  # type: ignore[arg-type]


def test_hook_verdict_three_states() -> None:
    allow = HookVerdict(action="allow")
    deny = HookVerdict(action="deny", reason="命中白名单外工具")
    assert allow.reason is None
    assert deny.action == "deny"
    with pytest.raises(ValidationError):
        HookVerdict(action="transform")  # type: ignore[arg-type]


def test_pending_call_carries_reason() -> None:
    pending = PendingCall(
        call=ToolCall(id="c1", name="rm", arguments="{}"),
        reason="删除操作需人工确认",
    )
    restored = PendingCall.model_validate_json(pending.model_dump_json())
    assert restored.reason == "删除操作需人工确认"


def test_run_snapshot_roundtrip_with_all_fields() -> None:
    snapshot = RunSnapshot(
        agent_name="demo",
        session_id="s1",
        messages=[Message(id="r-0", role="user", content="hi")],
        step_id=3,
        usage=Usage(input_tokens=10),
        pending=[PendingCall(call=ToolCall(id="c1", name="t", arguments="{}"), reason="需审批")],
        config=RunConfig(max_turns=5, wall_clock=timedelta(seconds=90)),
        no_progress=["fp-1"],
        status="pending",
        saved_at=123.0,
    )
    restored = RunSnapshot.model_validate_json(snapshot.model_dump_json())
    assert restored == snapshot
    assert restored.config.wall_clock == timedelta(seconds=90)


def test_run_config_defaults_and_overrides() -> None:
    cfg = RunConfig()
    assert cfg.max_turns is None
    assert cfg.approval_ttl is None
    assert cfg.no_progress_steps == 5
    explicit = RunConfig(max_turns=1, token_budget=1000, approval_ttl=timedelta(minutes=5))
    assert explicit.max_turns == 1
    assert explicit.approval_ttl == timedelta(minutes=5)


def test_run_context_generic_deps() -> None:
    class Deps:
        pass

    deps = Deps()
    ctx = RunContext[Deps](
        run_id="r1",
        deps=deps,
        usage=Usage(),
        session_id=None,
        step_id=2,
    )
    assert ctx.deps is deps
    assert ctx.session_id is None


@pytest.mark.parametrize(
    ("model_reason", "run_reason"),
    [
        ("stop", "stop"),
        ("tool_calls", "stop"),  # 非终态,循环内继续;映射仅为完整性
        ("length", "stop"),  # 截断仍以 stop 收尾,事实靠 usage 回溯
        ("content_filter", "guardrail"),
        (None, "stop"),  # 流式首帧 finish_reason 常为 null
    ],
)
def test_model_to_run_finish_reason(model_reason: str | None, run_reason: str) -> None:
    assert model_to_run_finish_reason(model_reason) == run_reason  # type: ignore[arg-type]
