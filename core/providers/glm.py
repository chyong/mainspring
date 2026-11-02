"""GLM(智谱)薄配置(T1-4 落地实现,共用 _openai_compat)。

协议层零专属代码,只提供端点 / 默认模型 / 画像。差异点:
    - 端点是智谱开放平台的 /api/paas/v4(OpenAI 兼容形状);密钥沿用厂商习惯名
      ZHIPUAI_API_KEY,不是 GLM_API_KEY(见 base.PROVIDER_SPECS);
    - GLM thinking 款输出 reasoning_content,由基类键名表承接进 Message.thinking
      (T3-9 默认不回传;T3-12 矩阵覆盖该映射);画像按工具 / json_object 保守声明。
"""

from __future__ import annotations

import httpx

from ..model import ModelProfile, ModelSettings
from ._openai_compat import OpenAICompatibleModel
from .base import build_provider, default_profile

__all__ = ["DEFAULT_MODEL", "create_model"]

DEFAULT_MODEL = "glm-4-flash"


def create_model(
    model: str = DEFAULT_MODEL,
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OpenAICompatibleModel:
    """构建 GLM 方言实例;密钥变量与端点差异见模块说明,其余与 OpenAI 官方同构。"""
    return OpenAICompatibleModel(
        profile=profile or default_profile("glm", model),
        provider=build_provider("glm", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
