"""T1-1:统一词汇表序列化 roundtrip + 强校验 + finish_reason 映射对照用例。

守护的架构面:types 是全框架的统一词汇表——消息落库、快照恢复、事件外发、
跨进程回放全部经由这些 pydantic 模型。因此每一条的契约都是双向的:
合法输入序列化往返必须逐字节保真(含 timedelta / SecretStr / discriminated union
这类易碎字段);非法输入(未知 part、未知 finish_reason、未知事件类型)必须在
边界被 ValidationError 拒绝,坏数据不许流入下游。
"""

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
    """消息往返保真:多 part 内容、thinking、签名逐字节不变——消息是落库与回放的最小单位。"""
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
    """discriminated union 拒绝未知 part:新内容类型必须显式进词汇表,不许混入。"""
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
    """参数化三个非法分支:url/data 全缺、两者同时给(必须互斥)、base64 缺 media_type
    ——media_type 缺失时解码方向无从判断,必须在构造期拒。
    """
    with pytest.raises(ValidationError, match=match):
        ImagePart(**kwargs)


def test_image_part_base64_requires_media_type_and_passes_when_given() -> None:
    part = ImagePart(data="AAA", media_type="image/jpeg")
    assert part.type == "image"
    assert part.url is None


def test_message_text_content_plain_string() -> None:
    assert Message(role="assistant", content="hi").text_content() == "hi"


def test_usage_merge_and_budget_tokens() -> None:
    """merge 逐字段相加;预算口径 = input + output + cache 读写,reasoning 不另计
    (它已含在 output 里,双计会让预算虚高)。
    """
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
    """工具三件套(spec / call / result)各自往返保真:untrusted、handle 等
    后加字段也必须在序列化中存活——字段悄悄丢是跨进程对账的经典事故。
    """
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
    """finish_reason 是封闭枚举:厂商私有的结束值在边界被拒,由 provider 层先归一化。"""
    with pytest.raises(ValidationError):
        ModelResponse(
            message=Message(role="assistant", content="x"),
            usage=Usage(),
            finish_reason="weird",  # type: ignore[arg-type]
        )


def test_run_event_validation_and_defaults() -> None:
    """事件默认值(schema_version / parent_run_id / ts)自动补齐;未知 type 在构造期拒绝
    ——事件是外发契约,坏事件不能出境。
    """
    event = RunEvent(run_id="r1", step_id=1, seq=0, type="run_started", payload={"agent_name": "a"})
    assert event.schema_version == 1
    assert event.parent_run_id is None
    assert event.ts > 0
    restored = RunEvent.model_validate_json(event.model_dump_json())
    assert restored == event
    with pytest.raises(ValidationError):
        RunEvent(run_id="r1", step_id=1, seq=0, type="unknown", payload={})  # type: ignore[arg-type]


def test_hook_verdict_three_states() -> None:
    """HookVerdict 是封闭动作集:随口发明的 action(transform)在边界被拒,
    钩子协议的每一步处置都必须是框架认识的。
    """
    allow = HookVerdict(action="allow")
    deny = HookVerdict(action="deny", reason="命中白名单外工具")
    assert allow.reason is None
    assert deny.action == "deny"
    with pytest.raises(ValidationError):
        HookVerdict(action="transform")  # type: ignore[arg-type]


def test_pending_call_carries_reason() -> None:
    """挂起调用必须携带给人看的 reason:审批界面与审计日志都靠它,不能只留一个光调用。"""
    pending = PendingCall(
        call=ToolCall(id="c1", name="rm", arguments="{}"),
        reason="删除操作需人工确认",
    )
    restored = PendingCall.model_validate_json(pending.model_dump_json())
    assert restored.reason == "删除操作需人工确认"


def test_run_snapshot_roundtrip_with_all_fields() -> None:
    """快照全字段往返,重点验 wall_clock 这类 timedelta 字段不被拍平——
    快照是恢复路径的唯一依据,任何字段失真都会在 resume 时放大。
    """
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
    """默认值语义:max_turns / approval_ttl 缺省即不限制,no_progress_steps 有内定阈值
    ——「不设就是无界」要成为显式契约而不是隐含惊喜。
    """
    cfg = RunConfig()
    assert cfg.max_turns is None
    assert cfg.approval_ttl is None
    assert cfg.no_progress_steps == 5
    explicit = RunConfig(max_turns=1, token_budget=1000, approval_ttl=timedelta(minutes=5))
    assert explicit.max_turns == 1
    assert explicit.approval_ttl == timedelta(minutes=5)


def test_run_context_generic_deps() -> None:
    """RunContext 的 deps 是泛型透传:同一对象原样到达指令函数与工具,
    框架不复制、不代理。
    """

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
    """模型层 → run 层 finish_reason 的全映射表。三条非平凡分支是易错点:
    tool_calls 只是「本步结束、循环继续」;length(截断)按 stop 收尾,事实靠
    usage 与截断回填回溯;流式首帧 finish_reason 常为 null,也归 stop。
    """
    assert model_to_run_finish_reason(model_reason) == run_reason  # type: ignore[arg-type]
