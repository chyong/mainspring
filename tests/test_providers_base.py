"""T1-3:Provider 工厂 / 默认 Profile / 能力降级守卫 / SDK 懒加载。

Provider 层把各家差异收敛成一张表(PROVIDER_SPECS)+ 几条通用规则:

① **凭据解析**:厂商环境变量兜底、MAINSPRING_<VENDOR>_ 前缀覆盖厂商变量、缺失时报出
   全部候选变量名;ollama 天然无密钥、默认打本地端点;
② **密钥即 SecretStr**:序列化产物随时可能进日志,明文出现即事故;
③ **能力降级**:硬能力(工具)缺位直接拒,软能力(并行 / 推理)折减并出警告,且不
   改写调用方传入的设置实例;
④ **换厂零代码**:同一 ChatModel 实现换 Provider 只差构造参数;SDK 懒加载,缺依赖
   时报出安装提示而非裸 ImportError。
"""

import pytest
from mainspring.errors import MainspringError, UnsupportedCapability
from mainspring.model import ChatModel, ModelProfile, ModelSettings, StreamEvent
from mainspring.providers import (
    PROVIDER_SPECS,
    apply_profile,
    build_provider,
    default_profile,
    lazy_import,
)
from mainspring.types import Message, ModelResponse, ToolSpec, Usage
from pydantic import SecretStr


def _tools() -> list[ToolSpec]:
    return [ToolSpec(name="get_weather", description="查询天气", parameters={})]


def test_build_provider_reads_vendor_env() -> None:
    """厂商环境变量直读:键名与 base_url 都来自 SPEC,一张表定一家。"""
    provider = build_provider("deepseek", environ={"DEEPSEEK_API_KEY": "sk-vendor"})
    assert provider.name == "deepseek"
    assert provider.base_url == "https://api.deepseek.com/v1"
    assert provider.api_key is not None
    assert provider.api_key.get_secret_value() == "sk-vendor"


def test_framework_env_overrides_vendor_env() -> None:
    """MAINSPRING_ 前缀优先于厂商变量:框架级覆盖不与 shell 里的厂商配置打架。"""
    env = {"MAINSPRING_DEEPSEEK_API_KEY": "sk-framework", "DEEPSEEK_API_KEY": "sk-vendor"}
    provider = build_provider("deepseek", environ=env)
    assert provider.api_key is not None
    assert provider.api_key.get_secret_value() == "sk-framework"


def test_missing_key_reports_env_names() -> None:
    """缺密钥时报出全部候选变量名:照着报错设环境变量就能跑,不用翻文档。"""
    with pytest.raises(MainspringError) as excinfo:
        build_provider("deepseek", environ={})
    message = str(excinfo.value)
    assert "MAINSPRING_DEEPSEEK_API_KEY" in message
    assert "DEEPSEEK_API_KEY" in message


def test_ollama_is_keyless_with_local_default() -> None:
    """ollama 无密钥设计:默认打本地端点,空环境变量也能建好 Provider。"""
    provider = build_provider("ollama", environ={})
    assert provider.base_url == "http://127.0.0.1:11434/v1"
    assert provider.api_key is None


def test_custom_gateway_needs_base_url_but_not_key() -> None:
    """自定义网关:base_url 必填(缺了构造期报错),密钥可选(内网网关常常匿名)。"""
    with pytest.raises(UnsupportedCapability):
        build_provider("my-gateway", environ={})

    provider = build_provider("my-gateway", base_url="http://10.0.0.8:8080/v1", environ={})
    assert provider.name == "my-gateway"
    assert provider.base_url == "http://10.0.0.8:8080/v1"
    assert provider.api_key is None


def test_provider_secret_never_serialized() -> None:
    """密钥序列化即掩码:dump 产物找不到明文,api_version 等非敏感字段照常保留。"""
    provider = build_provider(
        "openai",
        api_key="sk-super-secret",
        base_url="https://azure.example.com/openai/v1",
        api_version="2024-10-01",
    )
    dumped = provider.model_dump_json()
    assert "super-secret" not in dumped
    assert provider.api_version == "2024-10-01"


def test_default_profile_reads_vendor_capabilities() -> None:
    """画像默认值逐家核对:能力声明是 provider 侧的事实,不是运行期猜测。"""
    deepseek = default_profile("deepseek", "deepseek-chat")
    assert deepseek.supports_tools is True
    assert deepseek.supports_json == "json_object"
    assert deepseek.context_window == 65536

    ollama = default_profile("ollama", "qwen3:14b")
    assert ollama.supports_tools is True
    assert ollama.supports_json is None
    assert ollama.supports_parallel_tool_calls is False

    tuned = default_profile("openai", "gpt-5", supports_reasoning=True)
    assert tuned.supports_reasoning is True


def test_default_profile_rejects_unknown_provider() -> None:
    """未登记的 provider 构造期即拒:拼错名字不能静默落到某个默认行为。"""
    with pytest.raises(UnsupportedCapability):
        default_profile("unknown", "m")


def test_apply_profile_rejects_tools_when_unsupported() -> None:
    """硬能力缺位直接拒:不支持工具还带工具是配置错误,静默丢弃会改跑行为。"""
    profile = ModelProfile(model="no-tools", context_window=4096, supports_tools=False)
    with pytest.raises(UnsupportedCapability) as excinfo:
        apply_profile(profile, tools=_tools())
    assert "supports_tools" in str(excinfo.value)

    # 不给工具则不报错
    tools, settings, warnings = apply_profile(profile, tools=[])
    assert tools == []
    assert settings.timeout == 120.0
    assert warnings == []


def test_apply_profile_downgrades_soft_capabilities() -> None:
    """软能力折减而非报错:并行 / 推理关掉并出警告,调用方的设置实例保持原样。"""
    profile = ModelProfile(
        model="weak",
        context_window=4096,
        supports_tools=True,
        supports_parallel_tool_calls=False,
        supports_reasoning=False,
    )
    settings = ModelSettings(parallel_tool_calls=True, reasoning_effort="high")
    tools, resolved, warnings = apply_profile(profile, tools=_tools(), settings=settings)

    assert len(tools) == 1
    assert resolved.parallel_tool_calls is False
    assert resolved.reasoning_effort is None
    assert len(warnings) == 2
    # 原实例不被修改
    assert settings.parallel_tool_calls is True
    assert settings.reasoning_effort == "high"


class _StubModel(ChatModel):
    """仅用于证明「同一 ChatModel 实现换 Provider 零代码改动」。"""

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        raise NotImplementedError

    def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> StreamEvent:  # type: ignore[override]  # 测试桩,不参与真实流式路径
        raise NotImplementedError


def test_same_chat_model_swaps_provider_without_code_change() -> None:
    """官方 / Azure / 自建网关三连:同一实现、同一 profile、同一 settings,只差 Provider。"""
    env = {"OPENAI_API_KEY": "sk-official"}
    profile = default_profile("openai", "gpt-4o-mini")
    settings = ModelSettings(temperature=0.2)

    official = build_provider("openai", environ=env)
    azure = build_provider(
        "openai",
        environ=env,
        base_url="https://contoso.openai.azure.com/openai/v1",
        api_version="2024-10-01",
    )
    gateway = build_provider("gateway", base_url="http://192.168.1.20:8080/v1", environ={})

    models = [
        _StubModel(profile=profile, provider=p, settings=settings)
        for p in (official, azure, gateway)
    ]
    assert [m.provider.base_url for m in models] == [
        "https://api.openai.com/v1",
        "https://contoso.openai.azure.com/openai/v1",
        "http://192.168.1.20:8080/v1",
    ]
    assert all(m.profile == profile for m in models)
    assert all(m.settings.temperature == 0.2 for m in models)


def test_provider_specs_cover_all_dialect_modules() -> None:
    """注册表覆盖面守卫:新增方言模块必须同步登记 PROVIDER_SPECS,漏登记在此报警。"""
    assert {
        "openai",
        "deepseek",
        "qwen",
        "moonshot",
        "glm",
        "ollama",
        "anthropic",
        "gemini",
    } <= set(PROVIDER_SPECS)


def test_lazy_import_success_and_missing_dependency() -> None:
    """懒加载双向验证:可用则返回模块,缺失则报 MainspringError 并带安装提示。"""
    module = lazy_import("json")
    assert module.loads('{"a": 1}') == {"a": 1}

    with pytest.raises(MainspringError) as excinfo:
        lazy_import("definitely_missing_sdk_xyz", extra="some-package")
    assert "some-package" in str(excinfo.value)


def test_provider_extra_passthrough_and_secretstr_type() -> None:
    """extra 原样透传给 SDK 构造器;api_key 类型钉死 SecretStr,防实现偷懒用 str。"""
    provider = build_provider("openai", api_key="sk-x", extra={"organization": "org-1"})
    assert provider.extra == {"organization": "org-1"}
    assert isinstance(provider.api_key, SecretStr)
    assert provider.api_key.get_secret_value() == "sk-x"
    assert Usage().budget_tokens == 0
