"""DeepSeek 薄配置(T1-4 落地实现,共用 _openai_compat)。

仅 base_url / 默认模型与能力画像差异;deepseek-reasoner 的 reasoning_content
→ Message.thinking / Usage.reasoning_tokens 映射由基类 reasoning 键名表承接。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "deepseek-chat"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=profile or default_profile("deepseek", model),
        provider=build_provider("deepseek", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
