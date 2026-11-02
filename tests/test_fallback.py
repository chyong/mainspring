"""T3-3:FallbackModel 组合器——错误分类 / 冷却窗口 / 流式 ADR-003 / 降级事件。

主模型不是永远可靠的,组合器守四条边界,每条一组用例:

① **降级判定只认 error_type 词表**:invalid_request / content_filter 属于「换一家也错」,
   原样上抛——降级绝不掩盖请求本身的 bug;可降级错误换备选重试,全链失败时报**最后
   一次**的错误(链尾最接近真相),错误类型全程不洗白、不吞掉;
② **冷却窗口防雪崩**:失败方冷却期内直接跳过但留 cooldown 审计记录;全体冷却时按序
   照试(fail-open,宁可再撞一次也不谎报「无模型可用」);一次成功即解除冷却;
③ **流式边界遵守 ADR-003**:首字节前失败可降级;已推流后失败一律上抛——半截回答
   换模型重说会污染上下文;空流是合法终态,不算失败;
④ **降级记录只走 drain**:记录取走即清,Runner 在步间 drain 保证一次降级只进一次 trace。

冷却断言用可控时钟,不 sleep——时间相关用例不允许依赖真实流逝。
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from mainspring.agent import Agent
from mainspring.errors import ModelAPIError
from mainspring.model import (
    ConcurrencyLimitedModel,
    FallbackEvent,
    FallbackModel,
    ModelProfile,
    ModelSettings,
    StreamAggregator,
    StreamEvent,
    TestModel,
    drain_fallbacks,
)
from mainspring.runner import Runner
from mainspring.types import Message, ModelResponse, RunEvent, ToolSpec, Usage


class _Sink:
    """最小 sink:只收事件,便于断言顺序与 payload。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]


def _profile(model: str) -> ModelProfile:
    return ModelProfile(model=model, context_window=8192, supports_tools=True)


def _error(error_type: str = "server_error") -> ModelAPIError:
    return ModelAPIError(f"{error_type} 故障", error_type=error_type)


def _text(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text), usage=Usage(), finish_reason="stop"
    )


def _failing(model: str, error_type: str = "server_error") -> TestModel:
    """第 1 次抛可降级错误,之后正常回答。"""
    return TestModel([_error(error_type), _text(f"{model} 回答")], profile=_profile(model))


def _broken(model: str, error_type: str = "server_error", times: int = 1) -> TestModel:
    return TestModel([_error(error_type)] * times, profile=_profile(model))


def _healthy(model: str) -> TestModel:
    return TestModel([_text(f"{model} 回答")], profile=_profile(model))


class _Clock:
    """可控时钟:冷却窗口的断言不靠 sleep。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _BrokenStream(TestModel):
    """首字节前就失败(可降级)。"""

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        raise _error("server_error")
        yield  # pragma: no cover - 只为让本方法成为异步生成器


class _HalfStream(TestModel):
    """推了一帧再失败(不可降级,ADR-003)。"""

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(type="text", text="半个回答")
        raise _error("server_error")


class _EmptyStream(TestModel):
    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        return
        yield  # pragma: no cover - 空流


# ---------------------------------------------------------------- chat 降级


async def test_primary_server_error_degrades_to_backup() -> None:
    """可降级错误换到备选:回答来自 backup,降级记录字段完整且取走即清。"""
    model = FallbackModel(_failing("primary"), _healthy("backup"))

    response = await model.chat([Message(role="user", content="x")], [], ModelSettings())

    assert response.message.text_content() == "backup 回答"
    assert [event.model_dump() for event in model.drain_fallbacks()] == [
        {
            "from_model": "primary",
            "to_model": "backup",
            "error_type": "server_error",
            "reason": "error",
        }
    ]
    # 记录取走即清空:重复上报会让同一次降级在 trace 里出现两次
    assert model.drain_fallbacks() == []
    assert model.fallbacks_taken == 1


@pytest.mark.parametrize("error_type", ["invalid_request", "content_filter"])
async def test_non_degradable_errors_propagate(error_type: str) -> None:
    """invalid_request / content_filter 是「换一家也照错」的错:原样上抛,备选不试。"""
    backup = _healthy("backup")
    model = FallbackModel(_broken("primary", error_type), backup)

    with pytest.raises(ModelAPIError) as excinfo:
        await model.chat([Message(role="user", content="x")], [], ModelSettings())

    assert excinfo.value.error_type == error_type
    assert backup.call_count == 0  # 换一家也一样错,不该去撞第二次
    assert model.drain_fallbacks() == []


async def test_chain_tries_every_backup_in_order() -> None:
    """链式降级按声明序逐跳推进:每一跳留一条记录,链与失败计数如实记账。"""
    model = FallbackModel(
        _broken("p"), _broken("b1", "timeout"), _healthy("b2"), cooldown=10.0, clock=_Clock()
    )

    response = await model.chat([Message(role="user", content="x")], [], ModelSettings())

    assert response.message.text_content() == "b2 回答"
    assert [(event.from_model, event.to_model) for event in model.drain_fallbacks()] == [
        ("p", "b1"),
        ("b1", "b2"),
    ]
    assert model.chain == ["p", "b1", "b2"]
    assert model.failures == {"p": 1, "b1": 1, "b2": 0}


async def test_all_models_failing_raises_last_error() -> None:
    model = FallbackModel(_broken("p"), _broken("b1", "timeout"))

    with pytest.raises(ModelAPIError) as excinfo:
        await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert excinfo.value.error_type == "timeout"  # 报最后一次,别报成第一次


# ---------------------------------------------------------------- 冷却窗口


async def test_cooldown_skips_failed_model_and_records_reason() -> None:
    clock = _Clock()
    primary = _broken("primary")
    backup = TestModel([_text("backup 回答"), _text("backup 再回答")], profile=_profile("backup"))
    model = FallbackModel(primary, backup, cooldown=30.0, clock=clock)

    await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert model.cooldown_remaining("primary") == pytest.approx(30.0)
    model.drain_fallbacks()

    # 冷却期内再调:主模型根本不被调用,但仍留一条 cooldown 记录供审计
    response = await model.chat([Message(role="user", content="x")], [], ModelSettings())

    assert response.message.text_content() == "backup 再回答"
    assert primary.call_count == 1  # 没再打主模型
    assert [event.reason for event in model.drain_fallbacks()] == ["cooldown"]
    assert model.fallbacks_taken == 1  # 冷却跳过不计入「真正切走」

    # 冷却过期的边界:推进到窗口外,主模型重新被尝试
    clock.now += 31.0
    assert model.cooldown_remaining("primary") == 0.0
    primary.add(_text("primary 恢复"))
    response = await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert response.message.text_content() == "primary 恢复"
    assert primary.call_count == 2


async def test_all_cooling_down_fails_open() -> None:
    clock = _Clock()
    primary = _broken("p", times=2)
    backup = _broken("b1", times=2)
    model = FallbackModel(primary, backup, cooldown=30.0, clock=clock)

    with pytest.raises(ModelAPIError):
        await model.chat([Message(role="user", content="x")], [], ModelSettings())
    model.drain_fallbacks()

    # 两段都在冷却:按序照试(fail-open),而不是直接报「无模型可用」
    with pytest.raises(ModelAPIError):
        await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert (primary.call_count, backup.call_count) == (2, 2)


async def test_healthy_call_resets_cooldown() -> None:
    """一次成功即解除冷却:恢复探测不等窗口自然过期。"""
    primary = _failing("primary")  # 第 1 次失败,第 2 次成功
    model = FallbackModel(primary, _healthy("backup"), cooldown=30.0, clock=_Clock())

    await model.chat([Message(role="user", content="x")], [], ModelSettings())
    assert model.cooldown_remaining("primary") == pytest.approx(30.0)

    model._entries[0].cooldown_until = 0.0  # 手动放行,模拟冷却结束
    response = await model.chat([Message(role="user", content="x")], [], ModelSettings())

    assert response.message.text_content() == "primary 回答"
    assert model.cooldown_remaining("primary") == 0.0  # 成功即解除冷却


# ---------------------------------------------------------------- 流式边界


async def test_stream_degrades_when_failing_before_first_byte() -> None:
    model = FallbackModel(_BrokenStream(), _healthy("backup"))
    aggregator = StreamAggregator()
    async for event in model.stream([Message(role="user", content="x")], [], ModelSettings()):
        aggregator.feed(event)

    assert aggregator.result().message.text_content() == "backup 回答"
    assert [event.reason for event in model.drain_fallbacks()] == ["error"]


async def test_stream_midway_failure_is_not_degraded() -> None:
    """ADR-003:首字节已推出后失败一律上抛,不换模型重来(半截回答会污染上下文)。"""
    backup = _healthy("backup")
    model = FallbackModel(_HalfStream(), backup)

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in model.stream([Message(role="user", content="x")], [], ModelSettings()):
            pass

    assert excinfo.value.error_type == "server_error"
    assert backup.call_count == 0
    assert model.drain_fallbacks() == []


async def test_stream_empty_response_ends_cleanly() -> None:
    """空流(零事件)按正常结束处理:不算失败,不触发降级。"""
    model = FallbackModel(_EmptyStream(), _healthy("backup"))
    events = [
        event
        async for event in model.stream([Message(role="user", content="x")], [], ModelSettings())
    ]
    assert events == []
    assert model.drain_fallbacks() == []


async def test_stream_non_degradable_error_propagates() -> None:
    class BadRequestStream(TestModel):
        async def stream(
            self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
        ) -> AsyncIterator[StreamEvent]:
            raise _error("invalid_request")
            yield  # pragma: no cover

    backup = _healthy("backup")
    model = FallbackModel(BadRequestStream(), backup)
    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in model.stream([Message(role="user", content="x")], [], ModelSettings()):
            pass
    assert excinfo.value.error_type == "invalid_request"
    assert backup.call_count == 0


# ---------------------------------------------------------------- 组合与取用


def test_constructor_guards() -> None:
    """构造期守卫:没有备选、冷却为负,都不许带病进入运行期。"""
    with pytest.raises(ValueError, match="至少需要一个备选"):
        FallbackModel(_healthy("only"))
    with pytest.raises(ValueError, match="cooldown"):
        FallbackModel(_healthy("p"), _healthy("b"), cooldown=-1.0)


def test_profile_and_provider_pass_through() -> None:
    """组合器对外呈现主模型的身份:profile / provider / settings 都取自主模型。"""
    from mainspring.model import Provider

    primary = _healthy("primary")
    primary.provider = Provider(name="vendor", base_url="https://x")
    model = FallbackModel(primary, _healthy("backup"))

    assert model.profile.model == "primary"
    assert model.provider.name == "vendor"
    assert model.settings is primary.settings


async def test_drain_reaches_through_outer_wrappers() -> None:
    outer = ConcurrencyLimitedModel(FallbackModel(_broken("p"), _healthy("b")), limit=2)

    await outer.chat([Message(role="user", content="x")], [], ModelSettings())

    # 限流 / 录制回放常套在 FallbackModel 外面:不穿透取就会静默丢事件
    records = drain_fallbacks(outer)
    assert [(record.from_model, record.to_model) for record in records] == [("p", "b")]


def test_drain_cycle_is_safe() -> None:
    model: Any = TestModel()
    model.inner = model  # 人为制造自引用,穿透取不能死循环
    assert drain_fallbacks(model) == []


# ---------------------------------------------------------------- Runner 集成


async def test_runner_emits_model_fallback_event() -> None:
    sink = _Sink()
    agent = Agent(
        name="demo", instructions="", model=FallbackModel(_broken("primary"), _healthy("backup"))
    )

    result = await Runner(sink=sink).run(agent, "你好")

    assert result.message is not None and result.message.text_content() == "backup 回答"
    types = sink.types()
    # 降级发生在实际调用之前,顺序必须是 fallback → llm_call
    assert "model_fallback" in types
    assert types.index("model_fallback") < types.index("llm_call")
    payload = next(event for event in sink.events if event.type == "model_fallback").payload
    assert payload == {
        "from_model": "primary",
        "to_model": "backup",
        "error_type": "server_error",
        "reason": "error",
    }
    # 真正回答的是备选:llm_call 必须记备选的名字,否则成本归集算到主模型头上
    llm_payload = next(event for event in sink.events if event.type == "llm_call").payload
    assert llm_payload["model"] == "backup"
    assert types[-1] == "run_finished"


async def test_fallback_event_is_drained_between_steps() -> None:
    """一次降级只报一次:后续步骤不该再看到上一步的降级记录。"""
    sink = _Sink()
    agent = Agent(
        name="demo", instructions="", model=FallbackModel(_broken("primary"), _healthy("backup"))
    )

    await Runner(sink=sink).run(agent, "你好")

    assert len([event for event in sink.events if event.type == "model_fallback"]) == 1


def test_fallback_event_default_reason() -> None:
    """reason 不单独入参:按来源派生(报错降级 → error,冷却跳过 → cooldown)。"""
    event = FallbackEvent(from_model="a", to_model="b", error_type="timeout")
    assert event.reason == "error"


async def test_stream_all_candidates_failing_raises_last_error() -> None:
    model = FallbackModel(_BrokenStream(), _BrokenStream())

    with pytest.raises(ModelAPIError) as excinfo:
        async for _ in model.stream([Message(role="user", content="x")], [], ModelSettings()):
            pass
    assert excinfo.value.error_type == "server_error"
    assert len(model.drain_fallbacks()) == 1  # 两段都失败,记一次 p→b 的切换
