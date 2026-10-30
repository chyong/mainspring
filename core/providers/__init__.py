"""provider 方言层:OpenAI 兼容系 + 原生方言。

红线:
    provider 类型零泄漏——SDK 类型不出现在 core 公开 API 签名(T1-10 守卫);
    provider SDK 一律在本层内懒加载,永不进 core 依赖(T0-1);
    providers 之间禁止互相 import(import-linter 守卫,T0-2)。

鉴权与端点(Provider)与 API 方言(ChatModel 实现)正交分离(T1-3):
    同一 ChatModel 换 Provider(官方 → Azure → 自建网关 → Ollama)零代码改动。
"""

from .base import (
    PROVIDER_SPECS,
    ProviderSpec,
    apply_profile,
    build_provider,
    default_profile,
    lazy_import,
)

__all__ = [
    "PROVIDER_SPECS",
    "ProviderSpec",
    "apply_profile",
    "build_provider",
    "default_profile",
    "lazy_import",
]
