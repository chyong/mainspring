"""OpenAI 官方端点薄配置(T1-4 落地实现,共用 _openai_compat)。

鉴权经环境变量(OPENAI_API_KEY 约定,T1-3 定稿),密钥永不进事件 / trace / 序列化。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "gpt-4o-mini"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建 OpenAI 官方方言实例(base_url 可指向 Azure / 自建网关)。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("openai", model),
        provider=build_provider("openai", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
