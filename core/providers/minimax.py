"""MiniMax 薄配置(T3-12,共用 _openai_compat)。

OpenAI 兼容端点;历史版本要求 `GroupId` 查询参数,现端点已不需要,本层不引入
任何私有参数——需要时走 `Provider.extra` 或 `ModelSettings.extra_headers`。
思考款(如 M2)返回 `reasoning_content`,与 OpenAI 系同名,由基类键名表承接。
默认模型只作示例:厂商模型 id 变动频繁,首次使用前以官方模型列表为准——
`scripts/smoke_reasoning.py` 会第一时间用 404 把这个「示例 id」暴露出来。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "MiniMax-M2"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建 MiniMax 方言实例;历史 GroupId 参数本层不引入,需要时走 extra,见模块说明。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("minimax", model),
        provider=build_provider("minimax", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
