"""工具系统 v1(T1-5):签名即 schema、注册即收编、执行管道统一收口。

设计说明:

1. `@tool` 从函数签名 + 类型注解生成 JSON Schema(参数模型由 pydantic create_model
   动态构建),注解是唯一事实源,不写第二份 schema;
2. 校验失败回填结构化错误(字段路径 + 原因 + 修正提示),教模型自愈而不是炸 run;
3. 工具返回统一分隔标记包裹(`<tool_result>`),并对闭合标记做转义,防注入第一道防线;
4. 同步工具一律 `asyncio.to_thread`,不阻塞事件循环;异步工具直接 await;
5. 单工具墙钟由 ToolSpec.timeout 控制,超时转 is_error 回填;
6. 默认不重试任何工具;ToolRetryError 仅在声明 idempotent 时按 RetryPolicy 退避重试;
7. 同名注册冲突显式报错,未知工具调用转 is_error 回填(模型幻觉不炸 run);
8. strict=True 时 schema 按 OpenAI strict 规则清洗(additionalProperties=False、
   全部属性 required),有独立函数与测试;
9. untrusted 标记随 ToolResult 落库(护栏与审计可读,T2-3);
10. Tool 三件套本体归 types.py(T1-1),本模块只留 @tool / Tool / ToolRegistry / 执行管道。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, get_type_hints

from pydantic import BaseModel, ConfigDict, ValidationError, create_model

from .errors import MainspringError, ToolRetryError
from .model import RetryPolicy
from .types import ToolCall, ToolResult, ToolSpec

__all__ = [
    "TOOL_RESULT_CLOSE",
    "TOOL_RESULT_OPEN",
    "Tool",
    "ToolRegistry",
    "clean_schema_for_strict",
    "tool",
]

# 统一分隔标记(防注入第一道防线);闭合标记在包裹时转义,防模型侧提前闭合
TOOL_RESULT_OPEN = "<tool_result>"
TOOL_RESULT_CLOSE = "</tool_result>"


@dataclass(frozen=True)
class Tool:
    """可调用工具本体:ToolSpec 是可执行实现与 JSON Schema 的合体。"""

    spec: ToolSpec
    func: Callable[..., Any]
    params_model: type[BaseModel]
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    untrusted: bool = False

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.func)

    async def execute(self, call: ToolCall) -> ToolResult:
        """执行管道:JSON 解析 → 参数校验 → 调用(超时 / 幂等重试)→ 结果包裹。"""
        args = self._parse_arguments(call.arguments)
        if isinstance(args, str):  # 解析 / 校验失败:message 已面向模型
            return ToolResult(call_id=call.id, content=_wrap(args), is_error=True)

        attempts = self.retry_policy.max_attempts if self.spec.idempotent else 1
        for attempt in range(1, attempts + 1):
            try:
                value = await self._invoke(args)
            except ToolRetryError as exc:
                if attempt >= attempts:
                    return self._error(call, f"工具重试次数已用尽:{exc}")
                await asyncio.sleep(_backoff(self.retry_policy, attempt))
            except TimeoutError:
                return self._error(call, f"工具执行超时(>{self.spec.timeout}s)")
            except Exception as exc:  # 工具异常不炸 run,统一回填
                return self._error(call, f"工具执行失败:{type(exc).__name__}: {exc}")
            else:
                return ToolResult(
                    call_id=call.id,
                    content=_wrap(_stringify(value)),
                    untrusted=self.untrusted,
                )
        return self._error(call, "工具重试次数已用尽")

    async def _invoke(self, args: dict[str, Any]) -> Any:
        if self.is_async:
            return await asyncio.wait_for(self.func(**args), timeout=self.spec.timeout)
        return await asyncio.wait_for(
            asyncio.to_thread(self.func, **args), timeout=self.spec.timeout
        )

    def _parse_arguments(self, raw: str) -> dict[str, Any] | str:
        """解析并校验参数;失败返回面向模型的错误文本(str 标记与 dict 区分)。"""
        text = raw.strip() or "{}"
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            return (
                f"参数不是合法 JSON({exc.msg},位置 {exc.pos});"
                f"请输出 JSON 对象后重试。原始参数:{text[:400]}"
            )
        if not isinstance(payload, dict):
            return f"参数必须是 JSON 对象,收到 {type(payload).__name__};请修正后重试。"
        try:
            validated = self.params_model.model_validate(payload)
        except ValidationError as exc:
            return _format_validation_error(exc)
        return validated.model_dump()

    def _error(self, call: ToolCall, message: str) -> ToolResult:
        return ToolResult(call_id=call.id, content=_wrap(message), is_error=True)


class ToolRegistry:
    """工具注册表:注册即收编,执行入口统一走 Tool.execute。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, instance: Tool) -> Tool:
        if not isinstance(instance, Tool):
            raise TypeError("ToolRegistry.register 只接受 @tool 装饰后的 Tool 实例")
        name = instance.spec.name
        if name in self._tools:
            raise MainspringError(f"工具名冲突:{name} 已注册,不允许同名覆盖")
        self._tools[name] = instance
        return instance

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    @property
    def specs(self) -> list[ToolSpec]:
        return [instance.spec for instance in self._tools.values()]

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._tools

    async def execute(self, call: ToolCall) -> ToolResult:
        instance = self._tools.get(call.name)
        if instance is None:
            known = ", ".join(sorted(self._tools)) or "(空)"
            return ToolResult(
                call_id=call.id,
                content=_wrap(f"未注册的工具:{call.name};可用工具:{known}"),
                is_error=True,
            )
        return await instance.execute(call)


# ------------------------------------------------------------------ 装饰器


def tool(
    func: Callable[..., Any] | None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float = 60.0,
    strict: bool = False,
    idempotent: bool = False,
    untrusted: bool = False,
    retry: RetryPolicy | None = None,
) -> Tool | Callable[[Callable[..., Any]], Tool]:
    """把函数变成 Tool:支持 `@tool` 与 `@tool(name=..., timeout=...)` 两种写法。

    - 参数必须有类型注解(注解是 schema 唯一事实源);不支持 *args / **kwargs / self;
    - description 缺省取 docstring;
    - strict=True 时按 OpenAI strict 规则清洗 schema;
    - idempotent=True 才允许 ToolRetryError 触发 RetryPolicy 退避重试。
    """

    def decorate(target: Callable[..., Any]) -> Tool:
        if inspect.isasyncgenfunction(target):
            raise MainspringError("工具不支持异步生成器;请返回单个值")
        params_model = _build_params_model(target)
        schema = _parameters_schema(params_model)
        if strict:
            schema = clean_schema_for_strict(schema)
        resolved_name = name or target.__name__
        spec = ToolSpec(
            name=resolved_name,
            description=description or inspect.getdoc(target) or resolved_name,
            parameters=schema,
            timeout=timeout,
            strict=strict,
            idempotent=idempotent,
        )
        return Tool(
            spec=spec,
            func=target,
            params_model=params_model,
            retry_policy=retry or RetryPolicy(),
            untrusted=untrusted,
        )

    if func is not None:
        return decorate(func)
    return decorate


def _build_params_model(func: Callable[..., Any]) -> type[BaseModel]:
    try:
        hints = get_type_hints(func)
    except Exception:  # 局部前向引用无法解析时退回签名注解
        hints = {}
    fields: dict[str, tuple[Any, Any]] = {}
    for param_name, param in inspect.signature(func).parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            raise MainspringError(
                f"工具 {func.__name__} 不支持 *args / **kwargs:参数需逐个声明类型"
            )
        if param_name in ("self", "cls"):
            raise MainspringError(
                f"工具 {func.__name__} 不支持 self / cls:请使用普通函数或绑定方法"
            )
        annotation = hints.get(param_name, param.annotation)
        if annotation is inspect.Parameter.empty:
            raise MainspringError(
                f"工具 {func.__name__} 的参数 {param_name} 缺少类型注解(schema 的唯一事实源)"
            )
        default = param.default
        fields[param_name] = (
            (annotation, ...) if default is inspect.Parameter.empty else (annotation, default)
        )
    model_name = "".join(ch if ch.isalnum() else "_" for ch in func.__name__) + "Args"
    model: type[BaseModel] = create_model(  # type: ignore[call-overload]
        model_name,
        __config__=ConfigDict(extra="forbid"),
        **fields,
    )
    return model


def _parameters_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema.pop("title", None)
    schema.setdefault("type", "object")
    return schema


def clean_schema_for_strict(schema: dict[str, Any]) -> dict[str, Any]:
    """OpenAI strict 模式清洗:对象节点 additionalProperties=False + 全属性 required。

    strict 要求所有字段出现在 required(可选语义要用 nullable 表达),故 v1 直接把
    全部属性列为必填;调用方仍可用函数默认值兜底(模型漏传时 Pydantic 用默认值)。
    """
    cleaned: dict[str, Any] = _strict_node(schema)
    return cleaned


def _strict_node(node: Any) -> Any:
    if isinstance(node, list):
        return [_strict_node(item) for item in node]
    if not isinstance(node, dict):
        return node
    result = {key: _strict_node(value) for key, value in node.items()}
    properties = result.get("properties")
    if isinstance(properties, dict):
        result.setdefault("type", "object")
        result["additionalProperties"] = False
        result["required"] = list(properties)
    return result


# ------------------------------------------------------------------ 结果处理


def _wrap(content: str) -> str:
    safe = content.replace(TOOL_RESULT_CLOSE, r"<\/tool_result>")
    return f"{TOOL_RESULT_OPEN}\n{safe}\n{TOOL_RESULT_CLOSE}"


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump_json()
    return json.dumps(value, ensure_ascii=False, default=str)


def _format_validation_error(exc: ValidationError) -> str:
    lines = ["参数校验失败:"]
    for error in exc.errors():
        location = ".".join(str(item) for item in error["loc"]) or "<root>"
        lines.append(f"- {location}: {error['msg']}")
    lines.append("请按工具参数 schema 修正后重新调用。")
    return "\n".join(lines)


def _backoff(policy: RetryPolicy, attempt: int) -> float:
    raw = policy.initial_backoff * (2 ** (attempt - 1))
    delay: float = min(policy.max_backoff, raw * random.uniform(0.5, 1.5))
    return delay
