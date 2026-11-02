"""Provider 方言层:厂商 API 差异在此收敛为统一的 ChatModel 实现。

目录分两类:
    OpenAI 兼容系  openai / deepseek / qwen / moonshot / glm / ollama 与 T3-12 的
                   volcengine / hunyuan / minimax / baichuan / stepfun——全部共用
                   _openai_compat 的单一实现,模块本身只是「默认模型 + 端点 +
                   能力画像」的薄配置;
    原生方言       anthropic(Messages API)与 gemini(generateContent),协议形状
                   与 OpenAI 差异过大,各自独立直连。

红线(任一被破坏即架构破坏):
    provider 类型零泄漏——SDK 类型不出现在 core 公开 API 签名(T1-10 守卫);
    provider SDK 一律在本层内懒加载,永不进 core 依赖(T0-1);
    providers 之间禁止互相 import(import-linter 守卫,T0-2)。

鉴权与端点(Provider)与 API 方言(ChatModel 实现)正交分离(T1-3):
    同一 ChatModel 换 Provider(官方 → Azure → 自建网关 → Ollama)零代码改动。
    本包只 re-export base 的装配原语;各厂商模块的 create_model 才是使用方入口。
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
