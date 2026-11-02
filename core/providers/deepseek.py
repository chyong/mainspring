"""DeepSeek 薄配置(T1-4 落地实现,共用 _openai_compat)。

协议层(payload / SSE / 重试 / 错误映射)零专属代码,只提供端点 / 默认模型 / 画像。
差异点:
    - deepseek-chat 与 deepseek-reasoner 同一端点同一实现,只差模型名;reasoner 的
      reasoning_content → Message.thinking 由基类 reasoning 键名表承接,token 数进
      Usage.reasoning_tokens;
    - 上下文缓存自动开启,命中数在 usage.prompt_cache_hit_tokens,基类 CACHE_READ_KEYS
      已认全,经 from_prompt_total 折减为「未命中输入」(T3-8 口径);
    - 画像只声明 json_object(无 json_schema)、无视觉;换模型按需在配置层覆盖 Profile。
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
    """构建 DeepSeek 方言实例(即 OpenAICompatibleModel);差异点见模块说明。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("deepseek", model),
        provider=build_provider("deepseek", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
