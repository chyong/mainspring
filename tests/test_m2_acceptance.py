"""T3-11:M2 验收整合——三方言回归 / 主备降级 / Profile 红线 / 国内薄配置冒烟。

四组用例对应三条验收:

① **三方言回归**:同一份业务代码(同一个 `Agent` + 同一个工具 + 同一句输入)分别跑在
   OpenAI 兼容 / Anthropic / Gemini 三种方言上,工具调用参数与最终回答必须逐字一致。
   方言差异只能存在于 provider 层,**泄漏到业务层就是这一层的 bug**;
② **主备降级演练**:值得降级的错误(server_error)切到备选并落 `model_fallback` 事件;
   不值得降级的错误(invalid_request)原样上抛——降级链不能把配置错误洗成「换一家试试」;
③ **Profile 红线全覆盖**:每一项能力标志都要有「配错了会怎样」的用例:硬需求缺 →
   `UnsupportedCapability` 明确报错,软需求缺 → 降级为串行 / 忽略并留 warning。
   另外用一条自检用例锁住「能力标志与守卫用例一一对应」,防新增标志时忘记写守卫;
④ **国内主流薄配置冒烟回归**:`PROVIDER_SPECS` 全表逐家能装配;真机脚本的目标表
   与 `PROVIDER_SPECS` 不脱节(厂商名写错在 CI 就红,而不是等真机 404)。

第 ④ 组的真机部分(需要 key)不在 CI 里:CI 只保证「脚本与配置对得上」,
真机跑通由 `scripts/smoke_reasoning.py` 人工执行并在 docs 记结果。
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from mainspring.agent import Agent
from mainspring.config import ModelConfig, build_model
from mainspring.errors import MainspringError, ModelAPIError, UnsupportedCapability
from mainspring.model import FallbackModel, ModelProfile, ModelSettings, TestModel
from mainspring.providers import anthropic, gemini, openai
from mainspring.providers.base import PROVIDER_SPECS, default_profile
from mainspring.runner import Runner
from mainspring.tool import Tool, tool
from mainspring.types import ImagePart, Message, ModelResponse, RunEvent, TextPart, Usage

ROOT = Path(__file__).resolve().parents[1]


class _Sink:
    """最小 sink:只收事件。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    CALLS.append(f"{a},{b}")
    return a + b


TOOLS: list[Tool] = [add]
CALLS: list[str] = []  # 工具实际收到的参数(三方言对照用)


def _text_response(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text),
        usage=Usage(input_tokens=10, output_tokens=4),
        finish_reason="stop",
    )


def _profile(model: str, **overrides: Any) -> ModelProfile:
    return ModelProfile(model=model, context_window=8192, supports_tools=True, **overrides)


# ================================================== ① 三方言回归:一份业务代码


def _openai_tool_call() -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "add", "arguments": '{"a": 17, "b": 25}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    }


def _anthropic_tool_call() -> dict[str, Any]:
    return {
        "content": [
            {"type": "tool_use", "id": "toolu_1", "name": "add", "input": {"a": 17, "b": 25}}
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 12, "output_tokens": 8},
    }


def _gemini_tool_call() -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"functionCall": {"name": "add", "args": {"a": 17, "b": 25}}}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 8},
    }


def _openai_answer() -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": "17 加 25 等于 42。"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 20, "completion_tokens": 6},
    }


def _anthropic_answer() -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": "17 加 25 等于 42。"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 20, "output_tokens": 6},
    }


def _gemini_answer() -> dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "17 加 25 等于 42。"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 6},
    }


_DIALECTS = {
    "openai_compat": (_openai_tool_call, _openai_answer),
    "anthropic": (_anthropic_tool_call, _anthropic_answer),
    "gemini": (_gemini_tool_call, _gemini_answer),
}


def _dialect_model(name: str) -> Any:
    """按方言造模型:响应由 MockTransport 给,业务代码完全不感知是哪一家。"""
    script = list(_DIALECTS[name])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=script.pop(0)())

    transport = httpx.MockTransport(handler)
    if name == "anthropic":
        return anthropic.create_model(
            "claude-test",
            api_key="sk-test",
            profile=_profile("claude-test", supports_reasoning=True),
            transport=transport,
        )
    if name == "gemini":
        return gemini.create_model(
            "gemini-test",
            api_key="sk-test",
            profile=_profile("gemini-test"),
            transport=transport,
        )
    return openai.create_model(
        "gpt-test", api_key="sk-test", profile=_profile("gpt-test"), transport=transport
    )


@pytest.mark.parametrize("dialect", sorted(_DIALECTS))
async def test_same_agent_runs_identically_across_dialects(dialect: str) -> None:
    """同一份 Agent + 同一句输入,三种方言都必须调同一个工具、给出同一句回答。"""
    sink = _Sink()
    agent = Agent(
        name="calc",
        instructions="你是计算器,任何加法都调用 add 工具。",
        model=_dialect_model(dialect),
        model_settings=ModelSettings(temperature=0.0),
        tools=TOOLS,
    )

    result = await Runner(sink=sink).run(agent, "17 加 25 等于几?")

    assert result.status == "finished"
    assert result.finish_reason == "stop"
    assert result.message is not None
    assert result.message.text_content() == "17 加 25 等于 42。"
    # 工具真的执行了(走到 tool_call 事件),不是模型自己心算的
    assert [event.payload["name"] for event in sink.events if event.type == "tool_call"] == ["add"]
    assert sink.types() == [
        "run_started",
        "llm_call",
        "tool_call",
        "llm_call",
        "run_finished",
    ]


async def test_tool_arguments_are_identical_across_dialects() -> None:
    """三种方言解析出的调用参数必须逐字一致:参数解析差异是 provider 层的事。"""
    seen: dict[str, str] = {}
    for dialect in _DIALECTS:
        CALLS.clear()
        agent = Agent(
            name="calc",
            instructions="你是计算器,任何加法都调用 add 工具。",
            model=_dialect_model(dialect),
            tools=TOOLS,
            model_settings=ModelSettings(temperature=0.0),
        )
        await Runner(sink=_Sink()).run(agent, "17 加 25 等于几?")
        seen[dialect] = CALLS[0] if CALLS else "(未执行)"

    assert seen == {"openai_compat": "17,25", "anthropic": "17,25", "gemini": "17,25"}


# ================================================== ② 主备降级演练


async def test_primary_failure_degrades_to_fallback_with_event() -> None:
    """值得降级的错误 → 切备选、落 model_fallback 事件、结果来自备选。"""
    sink = _Sink()
    primary = TestModel(
        [ModelAPIError("主模型 503", error_type="server_error")], profile=_profile("primary-model")
    )
    backup = TestModel([_text_response("备选回答")], profile=_profile("backup-model"))
    chain = FallbackModel(primary, backup, cooldown=0)

    result = await Runner(sink=sink).run(
        Agent(name="demo", instructions="你是助手", model=chain), "你好"
    )

    assert result.message is not None
    assert result.message.text_content() == "备选回答"
    assert chain.fallbacks_taken == 1
    fallbacks = [event.payload for event in sink.events if event.type == "model_fallback"]
    assert fallbacks
    assert fallbacks[0]["error_type"] == "server_error"
    assert fallbacks[0]["from_model"] == "primary-model"
    assert fallbacks[0]["to_model"] == "backup-model"


async def test_non_degradable_error_is_not_swallowed_by_fallback() -> None:
    """invalid_request 换一家也一样错:必须原样上抛,不能靠降级掩盖配置错误。"""
    primary = TestModel([ModelAPIError("参数非法", error_type="invalid_request")])
    backup = TestModel([_text_response("备选回答")])
    chain = FallbackModel(primary, backup, cooldown=0)

    with pytest.raises(ModelAPIError):
        await Runner(sink=_Sink()).run(
            Agent(name="demo", instructions="你是助手", model=chain), "你好"
        )

    assert chain.fallbacks_taken == 0
    assert backup.call_count == 0


# ================================================== ③ Profile 红线全覆盖


async def test_missing_tools_capability_raises_before_any_call() -> None:
    """硬需求:声明无工具却注册了工具 → 明确报错,且一次 API 都没发。"""
    model = TestModel(
        [_text_response("不该被调用")],
        profile=ModelProfile(model="no-tools", context_window=8192),
    )

    with pytest.raises(UnsupportedCapability) as excinfo:
        await Runner(sink=_Sink()).run(
            Agent(name="demo", instructions="x", model=model, tools=TOOLS), "你好"
        )

    message = str(excinfo.value)
    assert "supports_tools" in message
    assert "no-tools" in message
    assert model.call_count == 0


async def test_missing_vision_capability_raises_before_sending_image() -> None:
    """硬需求:声明无视觉却发了图 → 请求发出前就报错(带消息序号,便于定位)。"""
    model = TestModel([_text_response("不该被调用")], profile=_profile("no-vision"))

    with pytest.raises(UnsupportedCapability) as excinfo:
        await Runner(sink=_Sink()).run(
            Agent(name="demo", instructions="x", model=model),
            [
                Message(
                    role="user",
                    content=[
                        TextPart(text="左半边什么颜色?"),
                        ImagePart(data="AAAB", media_type="image/png"),
                    ],
                )
            ],
        )

    message = str(excinfo.value)
    assert "supports_vision" in message
    assert "no-vision" in message
    assert model.call_count == 0  # 一次请求都没发出去


async def test_vision_capable_model_passes_the_same_guard() -> None:
    """同一条消息,声明了视觉就能过:守卫不能让正确配置也报错。"""
    model = TestModel(
        [_text_response("红色")], profile=_profile("with-vision", supports_vision=True)
    )

    result = await Runner(sink=_Sink()).run(
        Agent(name="demo", instructions="x", model=model),
        [
            Message(
                role="user",
                content=[
                    TextPart(text="左半边什么颜色?"),
                    ImagePart(url="https://example.com/a.png"),
                ],
            )
        ],
    )

    assert result.message is not None
    assert result.message.text_content() == "红色"


async def test_parallel_tool_degradation_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """软需求:不支持并行工具 → 串行,并且必须留 warning(静默降级是最坏的形态)。"""
    model = TestModel(
        [_text_response("好")],
        profile=_profile("serial-only", supports_parallel_tool_calls=False),
    )
    agent = Agent(
        name="demo",
        instructions="x",
        model=model,
        model_settings=ModelSettings(parallel_tool_calls=True),
    )

    with caplog.at_level(logging.WARNING, logger="mainspring.runner"):
        await Runner(sink=_Sink()).run(agent, "你好")

    assert any("parallel_tool_calls" in record.getMessage() for record in caplog.records)
    assert model.last_call is not None
    assert model.last_call.settings.parallel_tool_calls is False


async def test_reasoning_effort_degradation_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """软需求:不支持 reasoning → 参数忽略 + warning(发出去只会换回一个 400)。"""
    model = TestModel([_text_response("好")], profile=_profile("no-thinking"))
    agent = Agent(
        name="demo",
        instructions="x",
        model=model,
        model_settings=ModelSettings(reasoning_effort="high"),
    )

    with caplog.at_level(logging.WARNING, logger="mainspring.runner"):
        await Runner(sink=_Sink()).run(agent, "你好")

    assert any("reasoning_effort" in record.getMessage() for record in caplog.records)
    assert model.last_call is not None
    assert model.last_call.settings.reasoning_effort is None


def test_every_declared_capability_has_a_guard() -> None:
    """红线自检:Profile 上每个能力标志都要么有守卫,要么属「换一种正确做法」的策略分支。

    这条用例防的是「新增能力标志时忘记写守卫」:加了 `supports_audio` 却没定义
    「不支持时会怎样」,这里会红。
    """
    guarded = {
        "supports_tools",  # UnsupportedCapability(硬需求)
        "supports_vision",  # UnsupportedCapability(硬需求)
        "supports_parallel_tool_calls",  # 降级为串行 + warning(软需求)
        "supports_reasoning",  # 参数忽略 + warning(软需求)
    }
    # 这三个不是「守卫」而是「策略分支」:缺了会换一种正确做法而不是报错
    strategy = {
        "supports_json",  # 三策略:json_schema / json_object / 工具包装(T3-4)
        "supports_prompt_cache",  # cache_hint 不生效,纯优化(T3-8)
        "context_window",  # 上下文预算,由 ContextPolicy 使用(T3-7)
    }
    fields = set(ModelProfile.model_fields)

    assert guarded | strategy == fields - {"model", "max_output_tokens"}
    assert not (guarded & strategy)


def test_all_providers_have_a_conservative_profile() -> None:
    """全表逐家:默认画像能构建,能力标志类型正确,上下文窗口是正数。"""
    for vendor in PROVIDER_SPECS:
        profile = default_profile(vendor, "some-model")

        assert profile.context_window > 0
        assert isinstance(profile.supports_tools, bool)
        assert profile.supports_json in (None, "json_schema", "json_object")


# ================================================== ④ 国内主流薄配置冒烟回归


def _load_module(relative_path: str, name: str) -> Any:
    """按路径加载脚本(scripts / examples 都不是包,但它们是「配置与演示」,CI 要能检查)。"""
    path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 必须先登记进 sys.modules:dataclass 解析注解时要回查模块字典,否则报 NoneType
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_smoke_module() -> Any:
    return _load_module("scripts/smoke_reasoning.py", "mainspring_smoke_reasoning")


def test_smoke_targets_reference_known_providers() -> None:
    """真机脚本里的 vendor 必须都在 PROVIDER_SPECS 里:写错名字在 CI 就红,不等真机 404。"""
    module = _load_smoke_module()
    vendors = {target.vendor for target in module.TARGETS}
    keys = [target.key for target in module.TARGETS]

    assert vendors <= set(PROVIDER_SPECS)
    assert len(keys) == len(set(keys))  # --only 靠 key 前缀匹配,重复会串台
    assert {"volcengine", "hunyuan", "minimax", "baichuan", "stepfun"} <= vendors


@pytest.mark.parametrize(
    ("vendor", "key_env"),
    [
        ("volcengine", "ARK_API_KEY"),
        ("hunyuan", "HUNYUAN_API_KEY"),
        ("minimax", "MINIMAX_API_KEY"),
        ("baichuan", "BAICHUAN_API_KEY"),
        ("stepfun", "STEPFUN_API_KEY"),
    ],
)
def test_domestic_targets_skip_loudly_without_key(
    vendor: str, key_env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无 key 的目标必须打「跳过」而不是静默略过:少一行和「跑过没记」长得一模一样。"""
    monkeypatch.delenv(key_env, raising=False)
    module = _load_smoke_module()
    target = next(item for item in module.TARGETS if item.vendor == vendor)

    results: list[Any] = asyncio.run(module.run_target(target, "http://127.0.0.1:1/two-tone.png"))

    assert [result.status for result in results] == ["跳过"]
    assert key_env in results[0].detail


def test_domestic_name_mistake_lists_the_right_provider() -> None:
    """把「豆包」写成 doubao 要能一眼看到该写 volcengine——报错必须可执行。"""
    with pytest.raises(MainspringError) as excinfo:
        build_model(ModelConfig(provider="doubao", model="x"))

    assert "volcengine" in str(excinfo.value)


# ============================================ ⑤ 长会话压缩演示(演示脚本进 CI)


def test_long_session_demo_plateaus_inside_the_window() -> None:
    """演示脚本自己也要被验:不压缩会爆窗,压缩后整个 run 都在窗口内且末段稳定。

    这条用例的价值是把 examples 里的数字变成断言——否则「20 轮不爆窗」只是一句话,
    改坏了没人知道,示例照样打印一张漂亮的表。
    """
    module = _load_module("examples/long_session.py", "mainspring_long_session_demo")
    plain = asyncio.run(module._run("A", None))
    compact = asyncio.run(
        module._run("B", module.ContextPolicy(compact_threshold=0.8, keep_recent_turns=2))
    )

    assert len(plain.request_tokens) >= module.ROUNDS  # 20 轮真跑满了
    assert plain.peak > module.WINDOW  # 不压缩必然越过窗口预算
    assert compact.peak <= module.WINDOW  # 压缩后整个 run 都在窗口内
    assert compact.compactions  # 确实触发过压缩,不是「窗口大到用不上」
    assert compact.request_tokens[-1] == compact.request_tokens[-2]  # 末段已平台化
    assert compact.request_tokens[-1] < plain.request_tokens[-1]  # 末轮省下的就是压缩的收益
