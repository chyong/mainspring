"""Moonshot(Kimi)薄配置(T1-4 落地实现,共用 _openai_compat)。

协议层零专属代码,只提供端点 / 默认模型 / 画像。差异点:
    - 上下文缓存自动开启,命中数放在 usage 顶层 cached_tokens(非标准位置),基类
      CACHE_READ_KEYS 嵌套位与顶层都查,可直接承接;
    - thinking 款输出 reasoning_content,由基类键名表承接进 Message.thinking;
    - 上下文窗口随模型名后缀(-8k / -32k / -128k)差异极大,配置层按模型覆盖,
      不要信厂商级默认值。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "moonshot-v1-8k"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建 Moonshot 方言实例;缓存键名位置与窗口差异见模块说明。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("moonshot", model),
        provider=build_provider("moonshot", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
