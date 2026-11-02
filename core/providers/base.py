"""Provider 工厂 + 能力降级守卫(T1-3,§2.8 / §2.11)。

鉴权 / 端点(Provider)与 API 方言(ChatModel 实现)正交分离:同一 ChatModel 实现换
Provider(官方 → Azure → 自建网关 → Ollama)零代码改动。方言模块(openai.py /
anthropic.py 等)只经本模块的 build_provider + default_profile 装配数据,不直接碰
环境变量,也不在装配之外感知厂商差异。

职责边界(六轮终审):Provider / ModelProfile 本体归 model.py;本模块只留

    ProviderSpec        已知厂商的默认端点与密钥环境变量表
    build_provider      端点 + 密钥 → Provider(密钥只经环境变量进入)
    default_profile     厂商保守能力画像(逐模型差异由配置层覆盖,T1-11)
    apply_profile       能力降级守卫:硬需求缺 → UnsupportedCapability,
                        软需求(并行 / reasoning)→ 降级并告警
    check_message_capabilities  逐消息能力守卫:带图但 Profile 无视觉 → 立刻报错
    lazy_import         可选 SDK 懒加载,不进 core 依赖(T0-1)

密钥约定(T1-3 定稿):
    MAINSPRING_<PROVIDER>_API_KEY   框架覆盖位(最高优先级)
    <VENDOR>_API_KEY                厂商标准变量(兼容既有习惯,见 PROVIDER_SPECS)
ollama 无需密钥。密钥只进 Provider.api_key(SecretStr,序列化自动掩码),
永不进事件 / trace(T1-7 redaction 联动)。
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

from pydantic import SecretStr

from ..errors import MainspringError, UnsupportedCapability
from ..model import ModelProfile, ModelSettings, Provider
from ..types import ImagePart, Message, ToolSpec

__all__ = [
    "PROVIDER_SPECS",
    "ProviderSpec",
    "apply_profile",
    "build_provider",
    "check_message_capabilities",
    "default_profile",
    "lazy_import",
]


@dataclass(frozen=True)
class ProviderSpec:
    """已知厂商的端点 / 密钥约定 / 保守能力画像(PROVIDER_SPECS 的行项目)。

    - key_envs:厂商标准密钥变量名,排在框架覆盖位之后作为候选;
    - requires_key:云端厂商为 True;Ollama 置 False,零密钥请求因此放行;
    - capabilities:键名与 ModelProfile 的能力字段一一对应,经 default_profile 原样
      展开;只写厂商级「确定支持」的项,逐模型差异交给配置层(T1-11)。
    """

    base_url: str
    key_envs: tuple[str, ...] = ()
    requires_key: bool = True
    context_window: int = 32768
    capabilities: dict[str, Any] = field(default_factory=dict)


PROVIDER_SPECS: dict[str, ProviderSpec] = {
    # 官方端点(T1-9 换厂商只改 yaml 的基准)
    "openai": ProviderSpec(
        base_url="https://api.openai.com/v1",
        key_envs=("OPENAI_API_KEY",),
        context_window=128000,
        capabilities={
            "supports_tools": True,
            "supports_parallel_tool_calls": True,
            "supports_json": "json_schema",
            "supports_vision": True,
            # 服务端自动按前缀缓存(无需请求参数),命中数走 prompt_tokens_details.cached_tokens
            "supports_prompt_cache": True,
        },
    ),
    "deepseek": ProviderSpec(
        base_url="https://api.deepseek.com/v1",
        key_envs=("DEEPSEEK_API_KEY",),
        context_window=65536,
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
            # 自动上下文缓存(命中数在 usage.prompt_cache_hit_tokens)
            "supports_prompt_cache": True,
        },
    ),
    "qwen": ProviderSpec(
        # DashScope 兼容模式;密钥变量是阿里云习惯名 DASHSCOPE_API_KEY,与「qwen」无字面关系
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        key_envs=("DASHSCOPE_API_KEY",),
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
            "supports_prompt_cache": True,
        },
    ),
    "moonshot": ProviderSpec(
        base_url="https://api.moonshot.cn/v1",
        key_envs=("MOONSHOT_API_KEY",),
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
        },
    ),
    "glm": ProviderSpec(
        base_url="https://open.bigmodel.cn/api/paas/v4",
        key_envs=("ZHIPUAI_API_KEY",),  # 智谱开放平台沿用自家习惯名,不是 GLM_API_KEY
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
        },
    ),
    # 本机 Ollama(T0-5):OpenAI 兼容端点,零密钥;本地模型能力如实降级
    "ollama": ProviderSpec(
        base_url="http://127.0.0.1:11434/v1",
        requires_key=False,
        context_window=8192,
        capabilities={"supports_tools": True},
    ),
    # 国内主流厂商(T3-12):端点均为 OpenAI 兼容,换厂商只改 yaml 的 provider 与 model
    "volcengine": ProviderSpec(
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        key_envs=("ARK_API_KEY",),
        context_window=262144,
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
            "supports_vision": True,
            # 深度思考默认开;开关是请求字段(Provider.extra 的 thinking.type),不是档位
            "supports_reasoning": True,
        },
    ),
    "hunyuan": ProviderSpec(
        base_url="https://api.hunyuan.cloud.tencent.com/v1",
        key_envs=("HUNYUAN_API_KEY",),
        context_window=32768,
        capabilities={"supports_tools": True, "supports_json": "json_object"},
    ),
    "minimax": ProviderSpec(
        base_url="https://api.minimaxi.com/v1",
        key_envs=("MINIMAX_API_KEY",),
        context_window=204800,
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
            # M2 等思考款输出 reasoning_content,由基类键名表承接
            "supports_reasoning": True,
        },
    ),
    "baichuan": ProviderSpec(
        base_url="https://api.baichuan-ai.com/v1",
        key_envs=("BAICHUAN_API_KEY",),
        context_window=32768,
        capabilities={"supports_tools": True, "supports_json": "json_object"},
    ),
    "stepfun": ProviderSpec(
        base_url="https://api.stepfun.com/v1",
        key_envs=("STEPFUN_API_KEY",),
        context_window=131072,
        capabilities={
            "supports_tools": True,
            "supports_json": "json_object",
            "supports_vision": True,
        },
    ),
    # 原生方言(T3-1 / T3-2 落实现,此处只给端点与密钥约定)
    "anthropic": ProviderSpec(
        base_url="https://api.anthropic.com",
        key_envs=("ANTHROPIC_API_KEY",),
        context_window=200000,
        capabilities={
            "supports_tools": True,
            "supports_vision": True,
            "supports_prompt_cache": True,
        },
    ),
    "gemini": ProviderSpec(
        base_url="https://generativelanguage.googleapis.com",
        key_envs=("GOOGLE_API_KEY", "GEMINI_API_KEY"),
        context_window=1000000,
        capabilities={
            "supports_tools": True,
            "supports_json": "json_schema",
            "supports_vision": True,
            "supports_prompt_cache": True,  # 隐式缓存:cachedContentTokenCount
        },
    ),
}


def _key_env_names(name: str, spec: ProviderSpec | None) -> tuple[str, ...]:
    """按约定给出密钥环境变量候选名,顺序即优先级。

    框架覆盖位 MAINSPRING_<PROVIDER>_API_KEY 永远在前,厂商标准变量在后;
    build_provider 取第一个非空值,框架位因此可以压过厂商环境里的旧密钥。
    """
    prefix = f"MAINSPRING_{name.upper()}_API_KEY"
    vendor = spec.key_envs if spec is not None else ()
    return (prefix, *vendor)


def build_provider(
    name: str,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    api_version: str | None = None,
    extra: dict[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> Provider:
    """按厂商名构建 Provider:端点可覆盖、密钥只从环境变量读。

    密钥解析优先级:显式 api_key 参数 > 框架覆盖位 > 厂商标准变量(_key_env_names 的
    顺序);取得即包 SecretStr(序列化自动掩码),永不进事件 / trace(T1-7 联动)。

    - 已知厂商:未显式给 base_url 时用默认端点;requires_key 且无密钥即报错(报错列出变量名)。
    - 自建网关:未知厂商名 + 显式 base_url 合法,密钥可选(本地网关常无鉴权)。
    - 未知厂商且未给 base_url:报 UnsupportedCapability 并列出已知厂商。

    environ 参数供测试注入假环境,生产路径读真实 os.environ;除读取环境外无其他 IO。
    """
    normalized = name.strip().lower()
    spec = PROVIDER_SPECS.get(normalized)
    if spec is None and not base_url:
        known = ", ".join(sorted(PROVIDER_SPECS))
        raise UnsupportedCapability(
            f"未知 provider:{name};请显式给出 base_url 接入自建网关,或使用已知厂商:{known}"
        )

    env = os.environ if environ is None else environ
    candidates = _key_env_names(normalized, spec)
    resolved_key = api_key
    if not resolved_key:
        for env_name in candidates:
            if env.get(env_name):
                resolved_key = env[env_name]
                break
    if not resolved_key and spec is not None and spec.requires_key:
        raise MainspringError(
            f"provider {normalized} 缺少 API key:请设置环境变量 {candidates[0]}"
            + (f"(或厂商标准变量 {' / '.join(candidates[1:])})" if len(candidates) > 1 else "")
        )

    resolved_base_url = base_url or (spec.base_url if spec is not None else None)
    return Provider(
        name=normalized,
        base_url=resolved_base_url,
        api_key=SecretStr(resolved_key) if resolved_key else None,
        api_version=api_version,
        extra=dict(extra or {}),
    )


def default_profile(
    provider: str,
    model: str,
    *,
    context_window: int | None = None,
    **overrides: Any,
) -> ModelProfile:
    """给出厂商保守能力画像;逐模型差异在配置层(T1-11)覆盖。

    保守原则:厂商级默认只开「确定支持」的能力,reasoning / prompt cache 等
    模型级能力默认关闭,由 yaml 按模型显式打开——错开能力的代价是撞 provider 500,
    多关一个能力的代价只是少用一项优化。
    overrides 关键字在 spec.capabilities 之后展开,同名键以 overrides 为准;
    context_window 未给时取 spec 的保守估计值。
    """
    normalized = provider.strip().lower()
    spec = PROVIDER_SPECS.get(normalized)
    if spec is None:
        raise UnsupportedCapability(f"未知 provider:{provider}")
    window = context_window or spec.context_window
    return ModelProfile(
        model=model,
        context_window=window,
        **{**spec.capabilities, **overrides},
    )


def apply_profile(
    profile: ModelProfile,
    *,
    tools: Sequence[ToolSpec] = (),
    settings: ModelSettings | None = None,
) -> tuple[list[ToolSpec], ModelSettings, list[str]]:
    """能力降级守卫(§2.8):硬需求缺报错,软需求降级并告警。

    - 工具:Profile 不支持工具却传了工具 → UnsupportedCapability(静默清空会改变
      模型可见语义,失败要早要响);
    - parallel_tool_calls=True 但不支持 → 改 False(串行仍正确);
    - reasoning_effort 设置但不支持 thinking → 置 None(参数被忽略比 400 好)。

    返回(工具副本, 降级后的 settings, 告警列表);传入的 settings 实例不被修改,
    降级经 model_copy 生成新对象,调用方以返回值为准。视觉能力不归这里管:它取决于
    单条消息带没带图,由 check_message_capabilities 逐消息把关。
    """
    tool_list = list(tools)
    if tool_list and not profile.supports_tools:
        raise UnsupportedCapability(
            f"模型 {profile.model} 的 profile 未声明 supports_tools;"
            f"请改用支持工具的模型,或不给该模型注册工具"
        )

    resolved = settings or ModelSettings()
    updates: dict[str, Any] = {}
    warnings: list[str] = []

    if resolved.parallel_tool_calls and not profile.supports_parallel_tool_calls:
        updates["parallel_tool_calls"] = False
        warnings.append(f"模型 {profile.model} 不支持并行工具调用,parallel_tool_calls 已降级为串行")
    if resolved.reasoning_effort is not None and not profile.supports_reasoning:
        updates["reasoning_effort"] = None
        warnings.append(f"模型 {profile.model} 未声明 supports_reasoning,reasoning_effort 已忽略")

    if updates:
        resolved = resolved.model_copy(update=updates)
    return tool_list, resolved, warnings


def check_message_capabilities(profile: ModelProfile, messages: Sequence[Message]) -> None:
    """逐消息能力守卫(§2.8):消息里带图但 Profile 未声明视觉 → 立刻报错。

    为什么必须在这里拦而不是等厂商 400:各家的报错形状完全不同——有的说
    `image URLs are not currently supported`,有的说「内容格式不支持」,还有的把图悄悄
    丢掉只答文字。三种表现里只有最后一种最危险:run 全程无错、回答却是「我没看到图片」。
    能力标志已经在 Profile 里声明过,拿它做前置判断就没有理由去撞运行时。

    为什么是「报错」而不是「降级去掉图」:去图之后模型照样会答,只是答的是另一道题。
    让配置错误以配置错误的样子出现,比悄悄给一个自信的错误答案好得多。
    """
    if profile.supports_vision:
        return  # 常见路径:支持视觉的模型零开销,不做逐 Part 扫描
    for index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        if any(isinstance(part, ImagePart) for part in message.content):
            raise UnsupportedCapability(
                f"消息 #{index}(role={message.role})含图片,但模型 {profile.model} 的 profile "
                f"未声明 supports_vision;请改用支持视觉的模型,或移除该图片"
            )


def lazy_import(module_path: str, *, extra: str | None = None) -> ModuleType:
    """懒加载可选 provider SDK(T0-1:SDK 永不进 core 依赖)。

    core 硬依赖只有 pydantic + httpx;厂商 SDK 只在对应方言真正发起调用时进入。
    缺依赖时报 MainspringError 并给安装提示而不是裸 ImportError:调用方(Runner /
    CLI)据此把「本机缺 SDK」与「厂商接口出错」区分开——前者不是 ModelAPIError,
    不进重试 / 降级通道,该修环境而不是改请求。
    """
    try:
        return importlib.import_module(module_path)
    except ImportError as exc:  # pragma: no cover - 依赖安装失败的防御性分支
        hint = extra or module_path.split(".")[0]
        raise MainspringError(
            f"缺少可选依赖 {module_path}:请先安装对应 SDK(pip install {hint})"
        ) from exc
