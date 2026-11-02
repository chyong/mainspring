"""腾讯混元薄配置(T3-12,共用 _openai_compat)。

腾讯云 2026 起提供 OpenAI 兼容端点,鉴权走 `Authorization: Bearer $HUNYUAN_API_KEY`
(控制台直接申请 API Key,不需要走腾讯云 AK/SK 签名——需要签名的老接口不在本层支持范围)。
混元的思考款与非思考款共用同一端点,按模型名区分;思考字段与 OpenAI 系同名为
`reasoning_content`,由基类键名表承接。
默认模型只作示例:厂商模型 id 变动频繁,首次使用前以官方模型列表为准——
`scripts/smoke_reasoning.py` 会第一时间用 404 把这个「示例 id」暴露出来。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "hunyuan-turbos-latest"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建腾讯混元方言实例;密钥 / 思考款差异见模块说明,协议层零专属代码。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("hunyuan", model),
        provider=build_provider("hunyuan", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
