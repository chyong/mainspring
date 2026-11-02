"""Ollama 本机薄配置(T1-4 落地实现,共用 _openai_compat)。

差异点:
    - 零密钥:build_provider 对 requires_key=False 的厂商放行无鉴权请求,本地起
      服务即可全链路冒烟(T0-5 本地验证环境,零 token 成本);
    - base_url 默认 http://127.0.0.1:11434/v1,可指向远端 Ollama 等同协议端点;
    - ModelProfile 对本地模型如实降级:工具声明保留,JSON / 视觉 / reasoning 默认
      全关——本地模型能力参差,错开能力的代价是撞 500,少开只是少一项优化。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "qwen3:14b"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建本机 Ollama 方言实例(零密钥;base_url 可指向远端 Ollama)。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("ollama", model),
        provider=build_provider("ollama", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
