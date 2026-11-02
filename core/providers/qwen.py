"""Qwen(DashScope 兼容模式)薄配置(T1-4 落地实现,共用 _openai_compat)。

协议层零专属代码,只提供端点 / 默认模型 / 画像。差异点:
    - 端点是 DashScope 的 compatible-mode/v1(不是原生 dashscope SDK 路径);密钥用
      阿里云习惯名 DASHSCOPE_API_KEY,与「qwen」无字面关系(见 base.PROVIDER_SPECS);
    - qwen3 / thinking 款输出 reasoning_content,由基类键名表承接进 Message.thinking;
    - 画像只声明 json_object(兼容模式无 json_schema)与自动前缀缓存,无视觉:
      qwen-vl 系需在配置层显式打开 supports_vision 才能带图。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "qwen-plus"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建 Qwen 方言实例;密钥变量与端点差异见模块说明,其余与 OpenAI 官方同构。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("qwen", model),
        provider=build_provider("qwen", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
