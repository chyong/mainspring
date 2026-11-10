"""工具系统 v1(T1-5):签名即 schema、注册即收编、执行管道统一收口。

定位:工具是 Agent 与外部世界的边界,稳定性(任何失败都转 is_error 回填,不炸 run)与
安全(结果包裹转义、untrusted 标记)两条边界都在本层收口。数据流:模型产出 ToolCall
(arguments 为原文 JSON 字符串)→ Tool.execute 管道 → ToolResult(分隔标记包裹)→
Runner 以 role="tool" Message 回填上下文。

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
from typing import Any, get_type_hints, overload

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
    """可调用工具本体:ToolSpec(schema 元数据)+ func(实现)+ params_model(校验)三合一。

    Registry 与执行管道只认 Tool,不裸调 func;执行管道把失败统一收口为 is_error 回填,
    而不是向 run 传播异常。
    """

    spec: ToolSpec
    func: Callable[..., Any]
    params_model: type[BaseModel]
    retry_policy: RetryPolicy = field(default_factory=RetryPolicy)
    untrusted: bool = False

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.func)

    async def execute(self, call: ToolCall) -> ToolResult:
        """执行管道:JSON 解析 → 参数校验 → 调用(超时 / 幂等重试)→ 结果包裹。

        任何一步失败都收口为 is_error=True 的 ToolResult,错误文本面向模型、可自愈。
        重试只认 ToolRetryError(工具自己声明「这次值得重来」)且仅当 spec.idempotent;
        TimeoutError 与其余异常一律不重试,直接回填——工具层没有模型层那样的错误分类表,
        重试资格只能显式声明,不能靠错误形状猜。
        """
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
        # 循环内每条路径都已 return;此行仅为满足类型检查,正常不可达
        return self._error(call, "工具重试次数已用尽")

    async def _invoke(self, args: dict[str, Any]) -> Any:
        """带墙钟调用实现:异步直接 await,同步丢线程池(to_thread)不阻塞事件循环。"""
        if self.is_async:
            return await asyncio.wait_for(self.func(**args), timeout=self.spec.timeout)
        return await asyncio.wait_for(
            asyncio.to_thread(self.func, **args), timeout=self.spec.timeout
        )

    def _parse_arguments(self, raw: str) -> dict[str, Any] | str:
        """解析并校验参数;失败返回面向模型的错误文本(str 标记与 dict 区分)。"""
        text = raw.strip() or "{}"  # 无参工具常被模型省略 arguments,空串按空对象处理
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
    """工具注册表:注册即收编,执行入口统一走 Tool.execute。

    同名冲突显式报错而不覆盖——静默换实现会让「哪个实现生效」取决于注册顺序,不可审计。
    execute 对未注册的工具名回填 is_error 并附可用清单,把模型幻觉转成一次可自愈的纠错
    而非 run 失败;specs 按注册顺序输出(dict 保持插入序)。
    """

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, instance: Tool) -> Tool:
        """注册 Tool 实例,返回原实例(便于 `registry.register(tool(f))` 一行写完)。"""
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


@overload
def tool(
    func: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float = 60.0,
    strict: bool = False,
    idempotent: bool = False,
    untrusted: bool = False,
    retry: RetryPolicy | None = None,
) -> Tool: ...


@overload
def tool(
    func: None = None,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float = 60.0,
    strict: bool = False,
    idempotent: bool = False,
    untrusted: bool = False,
    retry: RetryPolicy | None = None,
) -> Callable[[Callable[..., Any]], Tool]: ...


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
    - 异步生成器显式拒绝:工具结果以单个 ToolResult 收口,流式语义 v1 未定义;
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
    """从函数签名构建 pydantic 参数模型(校验与 schema 生成的共同底座)。

    变长参数 / self / 缺注解都在注册时显式报错:注解是 schema 唯一事实源,缺了宁可
    注册即失败,不可执行时才炸。extra="forbid" 让模型多传参数也过不了校验,错误可回填自愈。
    """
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
    """参数模型转 JSON Schema:去掉 pydantic 按类名生成的 title 噪音;补 type:object 兜底。"""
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
    """递归清洗 schema 树,落实 OpenAI strict 的两条硬规则。

    对象节点一律 additionalProperties=False 且 required=全部属性(可选语义用 nullable
    表达,见 clean_schema_for_strict);list 逐项下钻,标量原样返回。
    """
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
    """用分隔标记包裹内容;正文里的闭合标记先转义,防模型伪造结果提前闭合(防注入)。"""
    safe = content.replace(TOOL_RESULT_CLOSE, r"<\/tool_result>")
    return f"{TOOL_RESULT_OPEN}\n{safe}\n{TOOL_RESULT_CLOSE}"


def _stringify(value: Any) -> str:
    """返回值统一转文本:str 原样、BaseModel 走 model_dump_json、其余 json.dumps(不可
    序列化对象由 default=str 兜底);None 转空串——「空输出」不是错误,区分交给 is_error。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump_json()
    return json.dumps(value, ensure_ascii=False, default=str)


def _format_validation_error(exc: ValidationError) -> str:
    """把 pydantic 校验错误转成面向模型的多行文本:字段路径 + 原因 + 修正提示。

    「教模型自愈」的一环——模型读到结构化错误即可修正参数重新调用,而不是 run 失败。
    """
    lines = ["参数校验失败:"]
    for error in exc.errors():
        location = ".".join(str(item) for item in error["loc"]) or "<root>"
        lines.append(f"- {location}: {error['msg']}")
    lines.append("请按工具参数 schema 修正后重新调用。")
    return "\n".join(lines)


def _backoff(policy: RetryPolicy, attempt: int) -> float:
    """退避公式与 model.call_with_retry 完全一致:指数增长 * 抖动(0.5~1.5)再夹上限。

    模型调用与工具重试共用 RetryPolicy 数据模型,退避行为也保持同一手感——运维调参时,
    一处的经验可以直接迁移到另一处。
    """
    raw = policy.initial_backoff * (2 ** (attempt - 1))
    delay: float = min(policy.max_backoff, raw * random.uniform(0.5, 1.5))
    return delay
