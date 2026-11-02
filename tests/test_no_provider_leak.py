"""T1-10:provider 类型零泄漏守卫(扫描 core 公开 API 签名)。

红线(§2.11 / providers/__init__ 注释):具体 provider 类型与厂商 SDK 类型不得出现在
core 公开签名中——公开面只认 ChatModel / Provider / ModelProfile 等方言无关抽象。

实现方式:遍历公开模块 `__all__` 里的每个符号,解析函数 / 方法的参数与返回注解、
数据类与 pydantic 模型的字段注解(含字符串注解的兜底匹配),任何指向
OpenAICompatibleModel 子类或厂商 SDK 模块的类型即判红。

CI 必跑:pytest 全量收集执行,文件内无 skip / xfail。
"""

from __future__ import annotations

import importlib
import inspect
import types
from collections.abc import Iterator
from typing import Any, get_args, get_origin, get_type_hints

import mainspring
import pytest
from mainspring.providers._openai_compat import OpenAICompatibleModel

# 公开 API 模块清单(与 test_public_api 的模块层快照同源;providers 只算包级公开面)
PUBLIC_MODULE_NAMES: tuple[str, ...] = (
    "types",
    "errors",
    "model",
    "tool",
    "agent",
    "runner",
    "session",
    "hooks",
    "guardrails",
    "tokens",
    "tracing",
    "config",
    "providers",
)

# 厂商 SDK 根模块:出现即泄漏(SDK 永不进 core 依赖,T0-1)
FORBIDDEN_SDK_ROOTS = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "dashscope",
        "zhipuai",
        "moonshot",
        "ollama",
        "groq",
        "mistralai",
        "cohere",
        "transformers",
        "torch",
        "langchain",
    }
)

# 具体实现类名:字符串注解无法解析时的兜底匹配
FORBIDDEN_NAME_TOKENS = ("OpenAICompatibleModel", "DeepSeekModel", "AnthropicModel")


class ProviderLeakError(AssertionError):
    """公开签名出现 provider 具体类型 / 厂商 SDK 类型。"""


def _iter_annotation_types(annotation: Any) -> Iterator[type]:
    """展开注解里的实际类型(泛型参数递归)。"""
    if isinstance(annotation, type):
        yield annotation
        return
    origin = get_origin(annotation)
    if origin is not None:
        for arg in get_args(annotation):
            yield from _iter_annotation_types(arg)


def _leaks_in(annotation: Any) -> list[str]:
    """判断单个注解是否泄漏 provider 类型。"""
    leaks: list[str] = []
    for typ in _iter_annotation_types(annotation):
        module_root = (getattr(typ, "__module__", "") or "").split(".")[0]
        if module_root in FORBIDDEN_SDK_ROOTS or issubclass(typ, OpenAICompatibleModel):
            leaks.append(f"{typ.__module__}.{typ.__qualname__}")
    text = str(annotation)
    for token in FORBIDDEN_NAME_TOKENS:
        if token in text and not leaks:
            leaks.append(f"字符串注解含 {token}")
    if "openai." in text and not leaks:
        leaks.append("字符串注解含 openai SDK 类型")
    return leaks


def _hints_of(obj: Any) -> list[Any]:
    """取注解:优先 get_type_hints 解析,失败则退回原始注解字符串继续兜底。"""
    hints: list[Any] = []
    try:
        hints.extend(get_type_hints(obj).values())
    except Exception:  # 字符串注解指向不存在的 SDK 时解析失败,交给兜底匹配
        hints.extend((getattr(obj, "__annotations__", None) or {}).values())
    return hints


def _annotations_of(obj: Any) -> list[Any]:
    """函数 / 类 / 数据模型的全部公开签名注解(类会展开方法)。"""
    annotations = _hints_of(obj)
    if inspect.isclass(obj):
        for name, member in vars(obj).items():
            if name.startswith("__"):
                continue
            if isinstance(member, (staticmethod, classmethod)):
                member = member.__func__
            if inspect.isfunction(member):
                annotations.extend(_hints_of(member))
    if callable(obj) and not inspect.isclass(obj):
        try:
            signature = inspect.signature(obj)
        except (TypeError, ValueError):
            pass
        else:
            for param in signature.parameters.values():
                if param.default is not inspect.Parameter.empty:
                    annotations.extend(_iter_annotation_types(param.default))
    return annotations


def scan_provider_leaks(modules: list[types.ModuleType]) -> list[str]:
    """扫描给定模块的公开符号签名,返回泄漏清单(空 = 干净)。"""
    violations: list[str] = []
    for module in modules:
        for name in getattr(module, "__all__", []):
            obj = getattr(module, name, None)
            if obj is None:
                continue
            for annotation in _annotations_of(obj):
                for leak in _leaks_in(annotation):
                    violations.append(f"{module.__name__}.{name}: {leak}")
    return sorted(set(violations))


def assert_no_provider_leaks(modules: list[types.ModuleType]) -> None:
    violations = scan_provider_leaks(modules)
    if violations:
        raise ProviderLeakError("公开签名出现 provider 具体类型:\n" + "\n".join(violations))


def _public_modules() -> list[types.ModuleType]:
    modules = [mainspring]
    modules.extend(importlib.import_module(f"mainspring.{name}") for name in PUBLIC_MODULE_NAMES)
    return modules


def test_public_api_has_no_provider_type_leaks() -> None:
    """全量扫描:主包与全部公开模块的每个 __all__ 符号,泄漏项逐一列进报告。"""
    assert_no_provider_leaks(_public_modules())


def test_guard_catches_deliberate_provider_class_leak() -> None:
    """守卫必须是「能红的那支枪」:注入真泄漏的假模块,守卫必须报警而不是恒绿。"""
    fake = types.ModuleType("fake_public_api")

    def leaky(model: OpenAICompatibleModel) -> None:
        return None

    fake.__all__ = ["leaky"]
    fake.leaky = leaky

    with pytest.raises(ProviderLeakError, match="OpenAICompatibleModel"):
        assert_no_provider_leaks([fake])


def test_guard_catches_deliberate_sdk_string_leak() -> None:
    fake = types.ModuleType("fake_public_api")

    def leaky(client: Any) -> None:
        return None

    # 模拟「字符串注解指向未安装的厂商 SDK」:get_type_hints 解析失败后由兜底匹配判红
    leaky.__annotations__["client"] = "openai.OpenAI"
    fake.__all__ = ["leaky"]
    fake.leaky = leaky

    with pytest.raises(ProviderLeakError, match="openai"):
        assert_no_provider_leaks([fake])
