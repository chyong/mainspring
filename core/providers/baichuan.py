"""百川智能薄配置(T3-12,共用 _openai_compat)。

OpenAI 兼容端点,鉴权走 `Authorization: Bearer $BAICHUAN_API_KEY`。
百川不提供独立的思考款开关,能力标志按工具 / JSON 对象保守声明。
默认模型只作示例:厂商模型 id 变动频繁,首次使用前以官方模型列表为准——
`scripts/smoke_reasoning.py` 会第一时间用 404 把这个「示例 id」暴露出来。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "Baichuan4-Turbo"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建百川方言实例;能力按工具 / json_object 保守声明,差异点见模块说明。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("baichuan", model),
        provider=build_provider("baichuan", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
