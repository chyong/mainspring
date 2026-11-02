"""火山方舟(豆包)薄配置(T3-12,共用 _openai_compat)。

端点就是 OpenAI 兼容形态,鉴权走 `Authorization: Bearer $ARK_API_KEY`。
模型 id 可填公开模型名,也可填自建推理接入点 id(`ep-...`)——后者常用来固定版本,
此时 Profile 的 context_window 要按接入点实际配置覆盖(默认值只是保守估计)。
**思考开关是请求字段**:`Provider.extra={"thinking": {"type": "disabled"}}` 关掉深度思考,
`enabled` 打开(默认开)。它不是 `reasoning_effort`——方舟不认 OpenAI 那套档位,
所以能力降级层面只声明 supports_reasoning,档位由 extra 直给。
默认模型只作示例:厂商模型 id 变动频繁,首次使用前以官方模型列表为准——
`scripts/smoke_reasoning.py` 会第一时间用 404 把这个「示例 id」暴露出来。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "doubao-seed-2-1-pro-260915"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建火山方舟(豆包)方言实例;思考开关经 Provider.extra 传请求字段,见模块说明。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("volcengine", model),
        provider=build_provider("volcengine", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
