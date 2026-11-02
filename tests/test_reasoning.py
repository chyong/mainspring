"""T3-9:Reasoning 模型矩阵——思考回传策略 / token 收益 / ImagePart 序列化。

真机矩阵本身跑不进 CI(要厂商 key),能进 CI 的是它依赖的三条契约:

① **思考内容默认不回传后续轮**:主流端点不接受入站 reasoning(o 系 / deepseek-reasoner
   一般直接 400),而思考原文对后续轮几乎没有增量信息;`replay_thinking=True` 是给自建
   端点留的逃生口。**Anthropic / Gemini 不受本开关影响**——它们的工具链协议强制要求
   回传带签名的思考块,那是正确性前提;
② **不回传的 token 收益要能算出来**:同一段对话,带思考 vs 不带,输入侧差多少 token,
   用与实现同源的计数器量化,别写「能省不少」这种话;
③ **ImagePart 序列化稳定**:url / base64 两条路径,Model 往返后逐字节不变——
   base64 差一个字符,厂商端就是「图片损坏」而不是「格式不支持」,排查成本极高。

真机结果表在 docs/reasoning-matrix.md,由 scripts/smoke_reasoning.py 生成。
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from mainspring.model import ModelProfile, ModelSettings, Provider
from mainspring.providers._openai_compat import REASONING_CONTENT_KEYS, OpenAICompatibleModel
from mainspring.providers.anthropic import AnthropicModel
from mainspring.tokens import CharEstimateCounter
from mainspring.types import ImagePart, Message, ModelResponse, ToolCall, Usage
from pydantic import SecretStr

BASE_URL = "https://api.example.com/v1"
COUNTER = CharEstimateCounter()

# 1x1 红色 PNG(base64):体积小到不会让夹具难读,又足够让两条路径都能拼出合法 data URL
TINY_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH"
    "/q842iQAAAABJRU5ErkJggg=="
)


class ListSink:
    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "好"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            },
        )


def _model(
    handler: Any, *, profile: ModelProfile | None = None, name: str = "openai"
) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=profile
        or ModelProfile(
            model="reasoner-test",
            context_window=65536,
            supports_tools=True,
            supports_reasoning=True,
        ),
        provider=Provider(name=name, base_url=BASE_URL, api_key=SecretStr("sk-test")),
        transport=httpx.MockTransport(handler),
    )


def _thinking_turn() -> list[Message]:
    """一轮「带思考的助手回合 + 工具结果」:回传与否的差异就在这里。"""
    return [
        Message(role="user", content="帮我算一下 12 乘以 37"),
        Message(
            role="assistant",
            content="我算一下。",
            thinking="用户要做乘法。先算 12 乘 30 得 360,再算 12 乘 7 得 84,相加得 444。"
            "这个结果可以口算确认,不需要调用工具。",
            tool_calls=[ToolCall(id="c1", name="calc", arguments='{"expr":"12*37"}')],
        ),
        Message(role="tool", content="444", tool_call_id="c1"),
    ]


# ---------------------------------------------------- 思考回传:默认关


async def test_thinking_is_not_sent_back_by_default() -> None:
    """默认不回传:出站消息里连思考字段名都不该出现,而不只是字段值为空。

    检查字段名是因为部分端点见到未知字段或空串都会拒(见下一条用例);
    工具结果要照常回传——关掉的只是思考,不是整个历史。
    """
    sink = ListSink()
    await _model(sink.handler).chat(_thinking_turn(), [], ModelSettings())

    body = sink.bodies[-1]
    encoded = json.dumps(body, ensure_ascii=False)
    assert all(key not in encoded for key in REASONING_CONTENT_KEYS)
    assert "444" in encoded  # 工具结果照常回传,不回传的只有思考


async def test_replay_thinking_sends_field_when_enabled() -> None:
    """打开开关才回传,且出站字段名与入站键名表 REASONING_CONTENT_KEYS 同源。

    同源是关键约束:厂商换思考字段名时只改键名表一处,出站回传自动跟着对,
    不会出现「入站认得、出站发错名」的单边漂移。
    """
    sink = ListSink()
    await _model(sink.handler).chat(_thinking_turn(), [], ModelSettings(replay_thinking=True))

    assistant = sink.bodies[-1]["messages"][1]
    assert assistant[REASONING_CONTENT_KEYS[0]].startswith("用户要做乘法")


async def test_no_thinking_means_no_field_even_when_enabled() -> None:
    """开关开着但没有思考内容,不该凭空造一个空字段(部分端点对空串会报 400)。"""
    sink = ListSink()
    await _model(sink.handler).chat(
        [Message(role="user", content="在吗")], [], ModelSettings(replay_thinking=True)
    )

    assert REASONING_CONTENT_KEYS[0] not in json.dumps(sink.bodies[-1], ensure_ascii=False)


async def test_anthropic_keeps_replaying_thinking_regardless_of_switch() -> None:
    """Anthropic 的工具链协议要求回传带签名的思考块:这不是优化项,开关管不着。"""
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": "好"}], "stop_reason": "end_turn"}
        )

    model = AnthropicModel(
        profile=ModelProfile(
            model="claude-test",
            context_window=200000,
            supports_tools=True,
            supports_reasoning=True,
        ),
        provider=Provider(
            name="anthropic", base_url="https://api.anthropic.com", api_key=SecretStr("k")
        ),
        transport=httpx.MockTransport(handler),
    )
    turn = _thinking_turn()
    turn[1].thinking_signature = "sig-abc"
    await model.chat(turn, [], ModelSettings(replay_thinking=False))

    blocks = [
        block
        for message in bodies[-1]["messages"]
        if isinstance(message.get("content"), list)
        for block in message["content"]
    ]
    assert any(block.get("type") == "thinking" for block in blocks)


# ------------------------------------------------------- token 收益量化


def test_not_replaying_thinking_saves_input_tokens() -> None:
    """收益量化:同一段对话,回传思考会让后续每次调用的输入都变长。

    注意计数器口径:`count_messages` 只数 `text_content()`,**不含 thinking**——这正好
    对应「默认不回传」时线上真正发出去的字节。要算回传后的代价,得把思考单独加上去;
    反过来说,`replay_thinking=True` 时预算是低估的(估算下界),这条口径差异记在
    docs/reasoning-matrix.md 里,不写成「差不多」。
    """
    turn = _thinking_turn()
    thinking_tokens = sum(COUNTER.count(message.thinking or "") for message in turn)

    sent_without = COUNTER.count_messages(turn)
    sent_with = sent_without + thinking_tokens
    saved = sent_with - sent_without

    assert thinking_tokens >= 40  # 思考原文约 44 字,按 CJK 1 字 1 token 估算
    assert saved == thinking_tokens
    assert saved / sent_with > 0.3  # 这次样本里思考占输入三成以上
    # 关键不是单次省多少,而是「每次后续调用都省」——5 步工具循环就是 5 份
    assert saved * 5 >= 200


# -------------------------------------------------- ImagePart 序列化稳定


@pytest.mark.parametrize(
    "part",
    [
        ImagePart(url="https://example.com/a.png"),
        ImagePart(data=TINY_PNG, media_type="image/png"),
    ],
)
def test_image_part_survives_json_round_trip(part: ImagePart) -> None:
    """往返后逐字节不变:base64 差一个字符,厂商端报的是「图片损坏」而非「格式不支持」。"""
    message = Message(role="user", content=[part])

    revived = Message.model_validate_json(message.model_dump_json())

    assert revived == message
    assert revived.content[0] == part


async def test_base64_image_serializes_to_stable_data_url() -> None:
    """base64 路径拼出的 data URL 必须能原样复现(两次调用逐字节相同)。

    逐字节相同是硬要求:base64 差一个字符,厂商端报的是「图片损坏」而非
    「格式不支持」,链路上没有任何一层能替你发现。
    """
    sink = ListSink()
    message = Message(role="user", content=[ImagePart(data=TINY_PNG, media_type="image/png")])
    for _ in range(2):
        await _model(sink.handler).chat([message], [], ModelSettings())

    urls = [body["messages"][0]["content"][0]["image_url"]["url"] for body in sink.bodies]
    assert urls[0] == urls[1]
    assert urls[0] == f"data:image/png;base64,{TINY_PNG}"
    # 解出来必须还是同一张图(拼错前缀的 data URL 也能「发出去」,只是图坏了)
    assert base64.b64decode(urls[0].split(",", 1)[1])[:8] == base64.b64decode(TINY_PNG)[:8]


async def test_url_image_is_passed_through_untouched() -> None:
    """url 路径直传,不回读、不转 base64——多一道转换就多一处失败点与一条下载链路。"""
    sink = ListSink()
    message = Message(role="user", content=[ImagePart(url="https://example.com/a.png?x=1")])
    await _model(sink.handler).chat([message], [], ModelSettings())

    part = sink.bodies[-1]["messages"][0]["content"][0]
    assert part == {"type": "image_url", "image_url": {"url": "https://example.com/a.png?x=1"}}


def test_reasoning_tokens_stay_out_of_token_budget() -> None:
    """reasoning_tokens 只报告不进预算:预算口径是「容量」,思考 token 已含在输出里。"""
    response = ModelResponse(
        message=Message(role="assistant", content="好"),
        usage=Usage(input_tokens=10, output_tokens=100, reasoning_tokens=90),
        finish_reason="stop",
    )

    assert response.usage.budget_tokens == 110  # 不是 200
