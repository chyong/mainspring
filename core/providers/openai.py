"""OpenAI 官方端点薄配置(T1-4 落地实现,共用 _openai_compat)。

协议实现(payload 构造 / SSE 流式 / 重试与错误映射)零专属代码,本模块只提供
三件数据:默认模型、官方端点与密钥约定、厂商级能力画像——gpt-4o 系全开
(工具 / 并行 / json_schema / 视觉 / 前缀缓存,见 base.PROVIDER_SPECS 的 openai 行)。

鉴权经环境变量(OPENAI_API_KEY 约定,T1-3 定稿),密钥永不进事件 / trace / 序列化;
base_url 换成 Azure / 自建网关地址即复用同一实现(请求形状不变)。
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
    """构建 OpenAI 官方方言实例;base_url 可指向 Azure / 自建网关(请求形状不变)。

    profile / settings 缺省时取厂商保守画像与空 settings;transport 仅测试注入。
    """
    return OpenAICompatibleModel(
        profile=profile or default_profile("openai", model),
        provider=build_provider("openai", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
