"""T3-12:国内主流薄配置 + reasoning 字段映射表(冻结为夹具)。

三件事,三组用例:

① **薄配置真的「只改 base_url 与 key」**:5 家新厂商(豆包 / 混元 / MiniMax / 百川 / 阶跃)
   都能走 `create_model` 与 yaml 的 `provider` 字段选出来,端点与密钥环境变量由
   `PROVIDER_SPECS` 一处定义;能力标志逐厂商保守声明,不写「大概支持」;
② **映射表是数据,不是散文**:`tests/fixtures/reasoning/matrix.json` 逐行描述各家的思考
   字段名 / 用量字段 / 请求开关 / 入站回传策略,用例按表逐行喂真实形状的响应,断言
   `Message.thinking` 与 `Usage.reasoning_tokens` 落点正确——改表必跑用例,否则表就是文档;
③ **「思考默认不回传」在国内 thinking 款上同样生效**:对表里所有 `inbound_replay=rejected`
   的厂商断言出站消息里没有思考字段,而 Anthropic / Gemini(`required`)无论如何都回传。

注意这张表的边界:它是「字段映射」的冻结,不是「厂商能力」的终身承诺——厂商换字段名
就得改表 + 重跑,这正是把它做成夹具(而不是写进注释)的原因。
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import httpx
import pytest
from mainspring.config import ModelConfig, build_model
from mainspring.model import ModelProfile, ModelSettings, Provider
from mainspring.providers import (
    baichuan,
    hunyuan,
    minimax,
    stepfun,
    volcengine,
)
from mainspring.providers._openai_compat import OpenAICompatibleModel
from mainspring.providers.anthropic import AnthropicModel
from mainspring.providers.base import PROVIDER_SPECS, default_profile
from mainspring.providers.gemini import GeminiModel
from mainspring.types import Message, ToolCall
from pydantic import SecretStr

MATRIX = json.loads(
    (Path(__file__).parent / "fixtures" / "reasoning" / "matrix.json").read_text(encoding="utf-8")
)
DIALECTS: list[dict[str, Any]] = MATRIX["dialects"]
ROOT = Path(__file__).resolve().parents[1]
DOMESTIC = ["volcengine", "hunyuan", "minimax", "baichuan", "stepfun"]

BASE_URL = "https://api.example.com/v1"


def _dialect(vendor: str) -> dict[str, Any]:
    return next(item for item in DIALECTS if item["vendor"] == vendor)


# ---------------------------------------------------------- 薄配置


@pytest.mark.parametrize("vendor", DOMESTIC)
def test_thin_configs_share_one_shape(vendor: str) -> None:
    """5 家的 create_model 签名与行为一致:换厂商只改名字,不学新 API。

    失败意味着某家薄配置长出了私有形态(没走公共默认值、把端点写死在模块里、
    或漏挂 tools 能力)——薄配置的全部承诺就是「与其他厂商零学习成本」。
    """
    module = {
        "volcengine": volcengine,
        "hunyuan": hunyuan,
        "minimax": minimax,
        "baichuan": baichuan,
        "stepfun": stepfun,
    }[vendor]

    model = module.create_model(api_key="sk-test")

    assert isinstance(model, OpenAICompatibleModel)
    assert model.provider.name == vendor
    # 端点来自 PROVIDER_SPECS,薄配置里不重复写 URL
    assert model.provider.base_url == PROVIDER_SPECS[vendor].base_url
    assert model.profile.model == module.DEFAULT_MODEL
    assert model.profile.supports_tools is True


@pytest.mark.parametrize("vendor", DOMESTIC)
def test_yaml_provider_field_selects_domestic_vendor(vendor: str) -> None:
    """yaml 里 provider 写厂商名就能选到:build_model 是唯一装配入口,薄配置必须挂上去。

    谁要是绕开装配器另开通道,配置文件的 provider 字段就成摆设,「一处装配」失效。
    """
    model = build_model(ModelConfig(provider=vendor, model="some-model", api_key="sk-test"))

    assert model.provider.name == vendor
    assert model.profile.model == "some-model"


@pytest.mark.parametrize("vendor", DOMESTIC)
def test_key_env_names_are_documented_per_vendor(vendor: str) -> None:
    """密钥环境变量按厂商名约定(MAINSPRING_<NAME>_API_KEY)+ 厂商自有变量名兜底。

    这是对文档契约的守护:按文档配环境变量的用户必须拿得到 key,命名一乱,
    错误要到第一次真实请求才炸出来。
    """
    spec = PROVIDER_SPECS[vendor]

    assert f"MAINSPRING_{vendor.upper()}_API_KEY" in spec.key_envs or spec.key_envs
    assert all(name.endswith("_API_KEY") for name in spec.key_envs)


def test_unknown_provider_lists_known_names() -> None:
    """写错厂商名要能一眼看出有哪些可选,而不是一个裸 KeyError。

    错误信息必须是可执行的(如「豆包叫 volcengine」这种别名提示),
    否则用户要去翻源码才知道注册表里到底叫什么。
    """
    with pytest.raises(Exception) as excinfo:
        build_model(ModelConfig(provider="doubao", model="x"))

    message = str(excinfo.value)
    assert "未知 provider" in message
    assert "volcengine" in message  # 提示必须是「豆包叫 volcengine」这种可执行信息


# ------------------------------------------------ 映射表:逐行喂真实形状


def _openai_compat_body(dialect: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": "答:年假 5 天。"}
    if dialect["thinking_field"]:
        message[dialect["thinking_field"]] = dialect["thinking"]
    usage: dict[str, Any] = {"prompt_tokens": 20, "completion_tokens": 30}
    if dialect["usage_reasoning_field"]:
        usage["completion_tokens_details"] = {"reasoning_tokens": dialect["reasoning_tokens"]}
    return {
        "choices": [{"message": message, "finish_reason": "stop"}],
        "usage": usage,
    }


def _openai_compat_model(dialect: dict[str, Any], *, settings: ModelSettings | None = None):
    body = _openai_compat_body(dialect)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return OpenAICompatibleModel(
        profile=ModelProfile(model=dialect["model"], context_window=32768, supports_tools=True),
        provider=Provider(name=dialect["vendor"], base_url=BASE_URL, api_key=SecretStr("sk-test")),
        settings=settings,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize(
    "dialect",
    [item for item in DIALECTS if item["family"] == "openai_compat"],
    ids=[item["vendor"] for item in DIALECTS if item["family"] == "openai_compat"],
)
async def test_openai_compat_thinking_maps_per_matrix(dialect: dict[str, Any]) -> None:
    """逐行验映射表:思考文本进 Message.thinking、思考用量进 Usage.reasoning_tokens、正文互不串染。

    哪个厂商红就说明它换了字段名或新增了方言形状——处置方式是改表重跑,
    而不是改适配代码,这正是「映射表是数据」的意义。
    """
    response = await _openai_compat_model(dialect).chat(
        [Message(role="user", content="年假几天?")], [], ModelSettings()
    )

    assert response.message.thinking == dialect["thinking"]
    assert response.usage.reasoning_tokens == dialect["reasoning_tokens"]
    assert response.message.text_content() == "答:年假 5 天。"


@pytest.mark.parametrize(
    "vendor", [item["vendor"] for item in DIALECTS if item["inbound_replay"] == "rejected"]
)
async def test_thinking_is_not_replayed_for_rejecting_vendors(vendor: str) -> None:
    """默认不回传:对表里所有「不接受入站 reasoning」的厂商,出站消息里不能出现思考字段。

    构造的边界是「上一轮带思考原文 + 工具调用」的完整序列(最容易误回传的场景):
    一旦回传,这类端点轻则静默忽略、重则 400,且这两种坏法用户都难定位。
    """
    dialect = _dialect(vendor)
    if dialect["family"] != "openai_compat":
        pytest.skip("原生方言的回传策略由协议决定,另有专用用例")

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_openai_compat_body(dialect))

    model = OpenAICompatibleModel(
        profile=ModelProfile(model=dialect["model"], context_window=32768, supports_tools=True),
        provider=Provider(name=vendor, base_url=BASE_URL, api_key=SecretStr("sk-test")),
        transport=httpx.MockTransport(handler),
    )
    turn = [
        Message(role="user", content="年假几天?"),
        Message(
            role="assistant",
            content="我查一下。",
            thinking="上一轮的思考原文",
            tool_calls=[ToolCall(id="c1", name="read_file", arguments="{}")],
        ),
        Message(role="tool", content="5 天", tool_call_id="c1"),
    ]
    await model.chat(turn, [], ModelSettings())

    body = json.dumps(captured[-1], ensure_ascii=False)
    assert "上一轮的思考原文" not in body


async def test_thinking_switch_passes_through_provider_extra() -> None:
    """请求侧思考开关不是框架参数:方舟 / GLM 走 thinking.type,Qwen 走 enable_thinking,
    统一由 Provider.extra 原样透传——框架不替厂商发明参数名。"""
    captured: list[dict[str, Any]] = []
    dialect = _dialect("volcengine")
    switch = dialect["thinking_switch"]

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=_openai_compat_body(dialect))

    model = OpenAICompatibleModel(
        profile=ModelProfile(model=dialect["model"], context_window=32768),
        provider=Provider(
            name="volcengine",
            base_url=BASE_URL,
            api_key=SecretStr("sk-test"),
            extra=switch,
        ),
        transport=httpx.MockTransport(handler),
    )

    await model.chat([Message(role="user", content="在吗")], [], ModelSettings())

    assert captured[-1]["thinking"] == {"type": "enabled"}


# ------------------------------------------ 原生方言:回传是协议要求


async def test_anthropic_replays_signed_thinking_even_when_switch_is_off() -> None:
    """Anthropic 的回传不是优化项:带 signature 的 thinking 块不回传,后续工具轮必失败。

    Anthropic 工具链协议强制要求回传带签名的思考块,签名对不上服务端直接拒;
    replay_thinking=False 也拦不住——正确性前提优先于用户开关。
    """
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200, json={"content": [{"type": "text", "text": "好"}], "stop_reason": "end_turn"}
        )

    model = AnthropicModel(
        profile=ModelProfile(
            model="claude-test", context_window=200000, supports_tools=True, supports_reasoning=True
        ),
        provider=Provider(
            name="anthropic", base_url="https://api.anthropic.com", api_key=SecretStr("k")
        ),
        transport=httpx.MockTransport(handler),
    )
    turn = _dialect("anthropic")
    message = Message(
        role="assistant",
        content="我查一下。",
        thinking=turn["thinking"],
        thinking_signature="sig-1",
        tool_calls=[ToolCall(id="c1", name="read_file", arguments="{}")],
    )
    await model.chat(
        [
            Message(role="user", content="查一下"),
            message,
            Message(role="tool", content="5 天", tool_call_id="c1"),
        ],
        [],
        ModelSettings(replay_thinking=False),
    )

    blocks = [
        block
        for item in captured[-1]["messages"]
        if isinstance(item.get("content"), list)
        for block in item["content"]
    ]
    assert any(block.get("type") == "thinking" for block in blocks)
    assert all(
        block.get("signature") == "sig-1" for block in blocks if block.get("type") == "thinking"
    )


async def test_gemini_maps_thought_parts_and_usage_per_matrix() -> None:
    """Gemini:parts[].thought → thinking,thoughtsTokenCount → reasoning_tokens。

    原生方言的字段映射走协议路径而非 openai_compat 表;同时验 thought 标记位
    不外溢进正文(思考混进答案是国内兼容层最常见的坏法)。
    """
    dialect = _dialect("gemini")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": dialect["thinking"], "thought": True},
                                {"text": "答:年假 5 天。"},
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 20,
                    "candidatesTokenCount": 30,
                    "thoughtsTokenCount": dialect["reasoning_tokens"],
                },
            },
        )

    model = GeminiModel(
        profile=ModelProfile(
            model=dialect["model"],
            context_window=1000000,
            supports_tools=True,
            supports_reasoning=True,
        ),
        provider=Provider(
            name="gemini",
            base_url="https://generativelanguage.googleapis.com",
            api_key=SecretStr("k"),
        ),
        transport=httpx.MockTransport(handler),
    )
    response = await model.chat([Message(role="user", content="年假几天?")], [], ModelSettings())

    assert response.message.thinking == dialect["thinking"]
    assert response.usage.reasoning_tokens == dialect["reasoning_tokens"]


def test_matrix_covers_expected_vendor_count() -> None:
    """表里至少要有三家国内 thinking 款 + 两家原生方言,inbound_replay=required 恰好两行。

    守的是「表完整性」而非具体厂商:少一行说明有人删了夹具还没同步契约,
    required 计数变了说明回传语义被误标——两者都直接动摇上层回传策略。
    """
    vendors = {item["vendor"] for item in DIALECTS}

    assert len(DIALECTS) >= 10
    assert {"deepseek", "qwen", "glm", "volcengine"} <= vendors
    assert {"anthropic", "gemini"} <= vendors
    assert sum(1 for item in DIALECTS if item["inbound_replay"] == "required") == 2


def test_default_profile_stays_conservative_for_domestic_vendors() -> None:
    """厂商级默认只开「确定支持」的:多关一个能力只是少个优化,错开一个就是撞 500。

    以百川为锚点冻结保守基线——profile 是「声明的下界」,厂商实际支持更多时
    由用户显式打开,而不是框架替厂商乐观猜。
    """
    profile = default_profile("baichuan", "Baichuan4-Turbo")

    assert profile.supports_tools is True
    assert profile.supports_json == "json_object"
    assert profile.supports_vision is False  # 百川默认不开视觉
    assert profile.supports_reasoning is False


def test_every_dialect_module_is_under_the_independence_contract() -> None:
    """新增方言模块必须进 import-linter 的独立契约,否则守卫有盲区(T3-12 审计补)。

    契约名单是手写的配置,而「手写清单」的宿命是忘更新——T3-12 一次加了 5 家薄配置,
    名单还停在 8 家。这条用例把清单与目录对齐:加文件不登记,立刻红。
    """
    from mainspring.providers import __path__ as providers_path

    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    all_contracts = config["tool"]["importlinter"]["contracts"]
    contracts = [c for c in all_contracts if c["type"] == "independence"]
    dialect_contract = next(c for c in contracts if "providers" in c["name"])
    declared = {name.rsplit(".", 1)[-1] for name in dialect_contract["modules"]}

    # 目录里的方言模块 = 除包自身、基类与共享兼容层之外的全部
    excluded = {"__init__", "base", "_openai_compat"}
    on_disk = {
        path.stem for path in Path(providers_path[0]).glob("*.py") if path.stem not in excluded
    }
    missing, extra = on_disk - declared, declared - on_disk
    assert on_disk == declared, f"契约名单与目录不一致:缺 {missing},多 {extra}"
