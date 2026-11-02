"""T3-4:结构化输出三策略——策略由 Profile 分派 / 校验反馈重试 / 与工具调用并存。

三策略由 Profile.supports_json 一档定死:json_schema → 原生 response_format(strict)、
json_object → prompt 注入 schema、None → 合成工具承载 schema。共同的底线:

① **校验反馈要喂回模型**:重试消息带错误明细 + 重来指令,不是盲重试;用量如实累计、
   attempts 记真实调用次数——重试不能白花钱;
② **只约束终答**:中间轮的工具调用原样透传不校验,合成工具调用折叠成普通助手消息,
   Runner 与工具管道看不到它;
③ **流式末帧校验**:finish 帧前完成校验,坏输出在收口前报错;tool_call 策略不支持
   流式,构造期拒绝。
"""

import pytest
from mainspring.agent import Agent
from mainspring.errors import UnsupportedCapability
from mainspring.model import (
    FallbackModel,
    ModelProfile,
    ModelSettings,
    StreamAggregator,
    TestModel,
)
from mainspring.output import (
    STRUCTURED_TOOL_NAME,
    OutputRetry,
    OutputValidationError,
    StructuredOutputModel,
    drain_output_retries,
    output_prompt,
    output_tools,
    parse_output,
    response_format_for,
    select_strategy,
)
from mainspring.runner import Runner, _parse_output_quietly
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from pydantic import BaseModel, Field


class Weather(BaseModel):
    """示例结构化输出。"""

    city: str
    temperature: float
    summary: str = Field(default="", max_length=20)


class _Sink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]


def _profile(supports_json: str | None, model: str = "m") -> ModelProfile:
    return ModelProfile(
        model=model, context_window=8192, supports_tools=True, supports_json=supports_json
    )


def _reply(text: str, *, tools: list[ToolCall] | None = None, usage: Usage | None = None):
    return ModelResponse(
        message=Message(role="assistant", content=text, tool_calls=tools or []),
        usage=usage or Usage(),
        finish_reason="tool_calls" if tools else "stop",
    )


VALID = '{"city": "上海", "temperature": 23.5, "summary": "多云"}'


# ---------------------------------------------------------------- 策略分派


@pytest.mark.parametrize(
    ("supports_json", "expected"),
    [
        ("json_schema", "json_schema"),
        ("json_object", "prompt_json"),
        (None, "tool_call"),
    ],
)
def test_strategy_is_driven_by_profile(supports_json: str | None, expected: str) -> None:
    """三档一一对位:Profile 声明什么能力就走什么策略,不存在运行期猜测。"""
    assert select_strategy(_profile(supports_json)) == expected


def test_plan_pieces_per_strategy() -> None:
    # 策略 A:原生 response_format,不要 prompt / 不要合成工具
    native = response_format_for(Weather, "json_schema")
    assert native is not None and native["type"] == "json_schema"
    assert native["json_schema"]["strict"] is True
    assert output_prompt(Weather, "json_schema") == ""
    assert output_tools(Weather, "json_schema") == []

    # 策略 B:prompt 注入,不带原生参数
    assert response_format_for(Weather, "prompt_json") is None
    prompt = output_prompt(Weather, "prompt_json")
    assert "JSON Schema" in prompt and "上海" not in prompt
    assert output_tools(Weather, "prompt_json") == []

    # 策略 C:合成工具承载 schema,prompt 指明要调它
    tools = output_tools(Weather, "tool_call")
    assert [spec.name for spec in tools] == [STRUCTURED_TOOL_NAME]
    assert tools[0].parameters["properties"]["city"]["type"] == "string"
    assert STRUCTURED_TOOL_NAME in output_prompt(Weather, "tool_call")


# ---------------------------------------------------------------- 解析


@pytest.mark.parametrize(
    "text",
    [
        VALID,
        f"```json\n{VALID}\n```",
        f"```\n{VALID}\n```",
    ],
)
def test_parse_accepts_plain_and_fenced_json(text: str) -> None:
    """裸 JSON 与 markdown 围栏都收:模型爱加代码围栏是常态,不因此判错。"""
    parsed = parse_output(Message(role="assistant", content=text), Weather)
    assert isinstance(parsed, Weather)
    assert parsed.city == "上海"


def test_parse_rejects_empty_bad_json_and_schema_mismatch() -> None:
    """三类失败各自归类:空输出、json_decode、schema 缺字段——报错能区分,反馈才有的放矢。"""
    with pytest.raises(OutputValidationError, match="输出为空"):
        parse_output(Message(role="assistant", content="   "), Weather)

    with pytest.raises(OutputValidationError) as excinfo:
        parse_output(Message(role="assistant", content="{不是 json"), Weather)
    assert "json_decode" in excinfo.value.errors[0]

    with pytest.raises(OutputValidationError) as excinfo:
        parse_output(Message(role="assistant", content='{"city": "上海"}'), Weather)
    assert any("temperature" in item for item in excinfo.value.errors)


# ---------------------------------------------------------------- 策略 A


async def test_json_schema_strategy_sets_response_format_and_validates() -> None:
    """策略 A 端到端:response_format 挂上 settings,合格输出一次通过、零重试记录。"""
    inner = TestModel([_reply(VALID)], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather)

    response = await model.chat([Message(role="user", content="天气")], [], ModelSettings())

    assert response.message.text_content() == VALID
    settings = inner.last_call.settings
    assert settings.response_format is not None
    assert settings.response_format["json_schema"]["name"] == "Weather"
    assert model.drain_retries() == []


async def test_retry_feeds_validation_errors_back_and_accumulates_usage() -> None:
    inner = TestModel(
        [
            _reply('{"city": "上海"}', usage=Usage(input_tokens=10, output_tokens=5)),
            _reply(VALID, usage=Usage(input_tokens=20, output_tokens=8)),
        ],
        profile=_profile("json_schema"),
    )
    model = StructuredOutputModel(inner, Weather)

    response = await model.chat([Message(role="user", content="天气")], [], ModelSettings())

    # 第二次拿到了合格输出
    assert response.message.text_content() == VALID
    # 反馈消息真的进了第二次调用:错误明细 + 重来指令
    second = inner.calls[1].messages
    feedback = second[-1].text_content()
    assert "temperature" in feedback and "JSON Schema" in feedback
    assert any("校验未通过" in message.text_content() for message in second)
    # 用量是两次之和,attempts 是真实调用次数(重试不能白花钱)
    assert response.usage.input_tokens == 30
    assert response.usage.output_tokens == 13
    assert response.attempts == 2
    assert [retry.attempt for retry in model.drain_retries()] == [1]


async def test_retry_exhausted_raises_with_details() -> None:
    """重试次数是硬约束不是建议:首次 + max_retries 次即收口,每次失败都留痕。"""
    inner = TestModel(
        [_reply("不是 JSON"), _reply("还是不是"), _reply("依旧不是")],
        profile=_profile("json_object"),
    )
    model = StructuredOutputModel(inner, Weather, max_retries=2)

    with pytest.raises(OutputValidationError):
        await model.chat([Message(role="user", content="天气")], [], ModelSettings())

    assert inner.call_count == 3  # 首次 + 2 次重试 = 上限
    assert len(model.drain_retries()) == 2


async def test_no_retry_when_max_retries_is_zero() -> None:
    """下限边界:max_retries=0 就是只调一次,一次不行直接报。"""
    inner = TestModel([_reply("不是 JSON")], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather, max_retries=0)

    with pytest.raises(OutputValidationError):
        await model.chat([Message(role="user", content="天气")], [], ModelSettings())
    assert inner.call_count == 1


async def test_constructor_rejects_negative_retries() -> None:
    """负数重试次数构造期即拒:不带病进入运行期。"""
    with pytest.raises(ValueError, match="max_retries"):
        StructuredOutputModel(TestModel(), Weather, max_retries=-1)


# ---------------------------------------------------------------- 策略 B / C


async def test_prompt_strategy_injects_instruction_and_has_no_native_format() -> None:
    """策略 B:schema 走 system 提示注入,不带原生 response_format——按画像声明行事。"""
    inner = TestModel([_reply(VALID)], profile=_profile("json_object"))
    model = StructuredOutputModel(inner, Weather)

    await model.chat([Message(role="user", content="天气")], [], ModelSettings())

    assert model.strategy == "prompt_json"
    assert inner.last_call.settings.response_format is None
    first = inner.last_call.messages[0]
    assert first.role == "system" and "JSON" in first.text_content()


async def test_tool_call_strategy_folds_final_answer_into_message() -> None:
    inner = TestModel(
        [
            _reply(
                "",
                tools=[
                    ToolCall(
                        id="c1",
                        name=STRUCTURED_TOOL_NAME,
                        arguments=VALID,
                    )
                ],
            )
        ],
        profile=_profile(None),
    )
    model = StructuredOutputModel(inner, Weather)

    response = await model.chat([Message(role="user", content="天气")], [], ModelSettings())

    # 合成工具被折叠成普通助手消息:Runner 与工具管道都看不到这个调用
    assert response.message.tool_calls == []
    assert response.message.text_content() == VALID
    assert any(spec.name == STRUCTURED_TOOL_NAME for spec in inner.last_call.tools)


async def test_tool_call_strategy_accepts_plain_json_when_model_skips_the_tool() -> None:
    """模型不调合成工具、直接吐文本 JSON 也要收:策略是承诺不是祈祷。"""
    inner = TestModel([_reply(VALID)], profile=_profile(None))
    model = StructuredOutputModel(inner, Weather)

    response = await model.chat([Message(role="user", content="天气")], [], ModelSettings())
    assert response.message.text_content() == VALID
    assert model.strategy == "tool_call"


async def test_intermediate_tool_calls_pass_through_unvalidated() -> None:
    """结构化只约束终答:中间轮带工具调用时原样透传,不校验也不折叠。"""
    call = ToolCall(id="c1", name="lookup", arguments='{"city": "上海"}')
    inner = TestModel([_reply("", tools=[call]), _reply(VALID)], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather)

    first = await model.chat([Message(role="user", content="天气")], [], ModelSettings())
    assert [item.name for item in first.message.tool_calls] == ["lookup"]

    second = await model.chat([Message(role="user", content="天气")], [], ModelSettings())
    assert second.message.tool_calls == []
    assert model.drain_retries() == []


# ---------------------------------------------------------------- 流式边界


async def test_stream_validates_at_the_end_and_forwards_finish() -> None:
    inner = TestModel([_reply(VALID)], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather)

    aggregator = StreamAggregator()
    types: list[str] = []
    async for event in model.stream([Message(role="user", content="天气")], [], ModelSettings()):
        aggregator.feed(event)
        types.append(event.type)

    assert types[-1] == "finish"  # 末帧校验通过后才放行
    assert aggregator.result().message.text_content() == VALID


async def test_stream_invalid_output_raises_before_finish() -> None:
    """校验失败在 finish 帧之前上抛:坏输出不能作为正常结束流出。"""
    inner = TestModel([_reply("不是 JSON")], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather)

    with pytest.raises(OutputValidationError):
        async for _ in model.stream([Message(role="user", content="天气")], [], ModelSettings()):
            pass


async def test_stream_passes_through_intermediate_tool_calls() -> None:
    """流式同样只约束终答:中间轮 tool_call 事件照发,finish 照常收口。"""
    call = ToolCall(id="c1", name="lookup", arguments="{}")
    inner = TestModel([_reply("", tools=[call])], profile=_profile("json_schema"))
    model = StructuredOutputModel(inner, Weather)

    events = [
        event
        async for event in model.stream([Message(role="user", content="天气")], [], ModelSettings())
    ]
    assert any(event.type == "tool_call" for event in events)
    assert events[-1].type == "finish"


async def test_stream_rejects_tool_call_strategy() -> None:
    """合成工具的折叠依赖拿到完整调用,流式增量给不了——构造期拒绝,不留半支持状态。"""
    model = StructuredOutputModel(TestModel(profile=_profile(None)), Weather)
    with pytest.raises(UnsupportedCapability, match="tool-call 策略不支持流式"):
        async for _ in model.stream([Message(role="user", content="x")], [], ModelSettings()):
            pass


# ---------------------------------------------------------------- 组合与取用


async def test_drain_reaches_through_outer_wrappers() -> None:
    """重试记录穿透组合器:FallbackModel 包住结构化模型,drain 仍要拿到内层明细。"""
    inner = TestModel(
        [_reply("坏"), _reply(VALID)],
        profile=_profile("json_schema"),
    )
    wrapped = FallbackModel(StructuredOutputModel(inner, Weather), TestModel([_reply(VALID)]))

    await wrapped.chat([Message(role="user", content="天气")], [], ModelSettings())
    assert [retry.attempt for retry in drain_output_retries(wrapped)] == [1]


def test_output_retry_model_shape() -> None:
    """OutputRetry 可序列化:errors 原样进 dump,进 trace / 事件 payload 不变形。"""
    retry = OutputRetry(attempt=1, strategy="json_schema", errors=["city: missing"])
    assert retry.model_dump()["errors"] == ["city: missing"]


# ---------------------------------------------------------------- Runner 集成


@tool
def lookup(city: str) -> str:
    """查询城市天气。"""
    return f"{city}: 23.5 度,多云"


async def test_runner_returns_parsed_output_and_emits_retry_events() -> None:
    sink = _Sink()
    inner = TestModel([_reply('{"city": "上海"}'), _reply(VALID)], profile=_profile("json_schema"))
    agent = Agent(name="weather", instructions="", model=inner, output_type=Weather, tools=[lookup])

    result = await Runner(sink=sink).run(agent, "上海天气如何?")

    assert isinstance(result.output, Weather)
    assert result.output.city == "上海"
    assert result.finish_reason == "stop"
    # 重试走输出侧护栏事件:phase=output,reason 带校验明细
    retries = [event for event in sink.events if event.type == "guardrail"]
    assert len(retries) == 1
    assert retries[0].payload["guardrail_name"] == "output_type"
    assert retries[0].payload["phase"] == "output"
    assert "temperature" in retries[0].payload["reason"]
    assert sink.types()[-1] == "run_finished"


async def test_runner_output_is_none_without_declaration() -> None:
    """未声明 output_type 就是纯聊天:不解析、不注入提示,输出恒为 None。"""
    inner = TestModel([_reply("普通回答")], profile=_profile("json_schema"))
    agent = Agent(name="plain", instructions="", model=inner)

    result = await Runner(sink=_Sink()).run(agent, "你好")
    assert result.output is None
    assert result.message is not None and result.message.text_content() == "普通回答"


async def test_runner_raises_when_retries_are_exhausted() -> None:
    """重试用尽就上抛;每次失败都在 trace 里留一条 output 侧 guardrail 事件。"""
    sink = _Sink()
    inner = TestModel(
        [_reply("不是 JSON"), _reply("还不是"), _reply("仍不是")], profile=_profile("json_schema")
    )
    agent = Agent(name="bad", instructions="", model=inner, output_type=Weather)

    with pytest.raises(OutputValidationError):
        await Runner(sink=sink).run(agent, "问题")

    attempts = [event.payload["attempt"] for event in sink.events if event.type == "guardrail"]
    assert attempts == [1, 2]
    assert "run_finished" not in sink.types()  # 失败就没有终态事件


def test_parse_output_quietly_never_raises_on_unstructured_tail() -> None:
    """收尾路径不重复抛错:护栏拦截 / 截断 / 带工具调用的终答一律 output=None。"""
    plain = Message(role="assistant", content="不是 JSON")
    assert _parse_output_quietly(Weather, plain) is None
    assert _parse_output_quietly(Weather, None) is None
    assert _parse_output_quietly(None, plain) is None
    with_tool = Message(
        role="assistant",
        content=VALID,
        tool_calls=[ToolCall(id="c1", name="lookup", arguments="{}")],
    )
    assert _parse_output_quietly(Weather, with_tool) is None
    assert _parse_output_quietly(Weather, Message(role="assistant", content=VALID)) is not None


async def test_runner_stream_carries_output_in_finish_event() -> None:
    """流式没有 RunResult 可拿,结构化结果随 run_finished 事件的 payload 出去。"""
    sink = _Sink()
    inner = TestModel([_reply(VALID)], profile=_profile("json_schema"))
    agent = Agent(name="weather", instructions="", model=inner, output_type=Weather)

    events = [event async for event in Runner(sink=sink).stream(agent, "上海天气")]

    assert events[-1].type == "run_finished"
    assert events[-1].payload["output"]["city"] == "上海"
    assert events[-1].payload["output"]["temperature"] == 23.5
    assert any(event.type == "llm_delta" for event in events)
