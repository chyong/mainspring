"""结构化输出三策略(T3-4):按 Profile 自动分派,不靠用户手配。

为什么要三套策略而不是三套 API:

    Profile.supports_json == "json_schema"  → 原生结构化输出(OpenAI / Gemini)
    Profile.supports_json == "json_object"  → 只支持「对象模式」:注入 schema 指令 + 校验重试
    Profile.supports_json is None           → 连对象模式都没有:把 schema 包成一个工具让模型调

分派看的是**模型能力**,不是调用方偏好——同一份 `Agent.output_type` 声明在三家方言上都能跑,
用户不需要知道自己在哪一档。

两条边界写死在实现里:

1. **校验失败要反馈重试,且成本不许吞**:每次重试都是一次真实调用,用量逐次累加后随最终响应
   返回(`ModelResponse.usage` 是三次调用之和,`attempts` 是真实调用次数)。重试次数用尽抛
   `OutputValidationError`,错误里带每次的校验明细,排查不用靠猜;
2. **结构化只约束终答**:中间轮该调工具照调(wrapper 见到 tool_calls 原样透传,不校验也不
   折叠)——否则「先查数再总结」这类任务会在第一步就被判「输出不合 schema」。

策略 C(tool_call)的折叠:模型调用合成的 `final_answer` 工具时不进工具管道,而是就地翻成
一条普通助手消息(content 是 JSON 参数原文)。因此它不会被执行、不会落 tool 消息、也不经过
Hook 白名单——**合成工具没有副作用**,把它当真实工具审反而会误导。

v1 边界(如实记录):流式下结构化校验不重试(已推出的半个答案不能撤回),失败直接上抛;
重试过程中的临时反馈消息不进 Session 历史(只在模型层存在),历史里只有最终答案。

用法:用 `StructuredOutputModel(inner, OutputModel)` 包住任意 ChatModel 再交给 Runner,
套在模型链哪个位置都行;重试明细沿包装链由 `drain_output_retries` 收集(与 `drain_fallbacks`
同一套遍历),由 Runner 发 output 侧 guardrail 事件。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from .errors import AgentRunError, UnsupportedCapability
from .model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    StreamAggregator,
    StreamEvent,
    _walk_models,
)
from .types import Message, ModelResponse, ToolSpec, Usage

__all__ = [
    "STRUCTURED_TOOL_NAME",
    "OutputRetry",
    "OutputStrategy",
    "OutputValidationError",
    "StructuredOutputModel",
    "drain_output_retries",
    "output_prompt",
    "output_tools",
    "parse_output",
    "response_format_for",
    "select_strategy",
]

# 策略 C 的合成工具名(不是真实工具:只承载 schema,不执行)
STRUCTURED_TOOL_NAME = "final_answer"

OutputStrategy = Literal["json_schema", "prompt_json", "tool_call"]

_FENCE_OPEN = "```"


class OutputValidationError(AgentRunError):
    """结构化输出校验失败(重试用尽)。

    errors 是**最后一次**失败的校验明细(历次记录走 OutputRetry / drain_retries,不堆进
    异常);继承 AgentRunError,调用方按运行错误的同一捕获面处理,无需特判。
    """

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class OutputRetry(BaseModel):
    """一次「校验失败 → 反馈重试」记录(审计用:第几次、哪条策略、错在哪)。

    attempt 从 1 计,即第几次真实调用;经 drain_retries 取走后由 Runner 发 guardrail 事件。
    """

    attempt: int
    strategy: str
    errors: list[str]


def select_strategy(profile: ModelProfile) -> OutputStrategy:
    """Profile 三态 → 策略(§2.8):json_schema / json_object / 不支持。

    只读 supports_json 一个字段的纯函数:同一 profile 恒定映射同一策略,是
    StructuredOutputModel 构造期分派的唯一依据——分派错档,注入的指令/工具全会错位。
    """
    if profile.supports_json == "json_schema":
        return "json_schema"
    if profile.supports_json == "json_object":
        return "prompt_json"
    return "tool_call"


def response_format_for(
    output_type: type[BaseModel], strategy: OutputStrategy
) -> dict[str, Any] | None:
    """策略 A 的原生 response_format;其余策略返回 None(不下发无意义的参数)。

    name 取 output_type 类名,schema 由 pydantic 现场导出——与 parse_output 校验用的
    model_validate 同源,「下发给模型的约束」和「本地校验的标尺」不会各说各话。
    """
    if strategy != "json_schema":
        return None
    return {
        "type": "json_schema",
        "json_schema": {
            "name": output_type.__name__,
            "schema": output_type.model_json_schema(),
            "strict": True,
        },
    }


def output_tools(output_type: type[BaseModel], strategy: OutputStrategy) -> list[ToolSpec]:
    """策略 C 的合成工具声明(仅承载 schema;不注册进 ToolRegistry)。

    非策略 C 返回空列表;调用方按 [*用户工具, *合成工具] 拼接(chat/stream 均如此),
    合成工具排尾部,不挤占用户工具的展示位置。
    """
    if strategy != "tool_call":
        return []
    return [
        ToolSpec(
            name=STRUCTURED_TOOL_NAME,
            description=f"提交最终答案,必须是符合 {output_type.__name__} schema 的 JSON 对象",
            parameters=output_type.model_json_schema(),
        )
    ]


def output_prompt(output_type: type[BaseModel], strategy: OutputStrategy) -> str:
    """注入 system 尾部的结构化指令(策略 A 不需要:约束已经在原生参数里)。

    两个变体:prompt_json 要求纯 JSON 文本;tool_call 明示「中间步骤可正常调其他工具」,
    防止模型把中间轮也当 final_answer 提交。schema 序列化固定 sort_keys,同一 output_type
    生成的指令文本逐字节稳定——prompt 缓存与 fixture 请求指纹不因字典序波动而漂移。
    """
    if strategy == "json_schema":
        return ""
    schema = json.dumps(output_type.model_json_schema(), ensure_ascii=False, sort_keys=True)
    if strategy == "prompt_json":
        return (
            "## 输出格式(硬性要求)\n"
            f"最终答案必须是一个 JSON 对象,符合以下 JSON Schema:{schema}\n"
            "只输出该 JSON,不要代码围栏、不要解释、不要多余文字。"
        )
    return (
        "## 输出格式(硬性要求)\n"
        f"给出最终答案时,必须调用工具 `{STRUCTURED_TOOL_NAME}`,参数符合以下 JSON Schema:{schema}\n"
        "中间步骤可以正常调用其他工具;不要用纯文本形式给出最终答案。"
    )


def parse_output(message: Message, output_type: type[BaseModel]) -> BaseModel:
    """从助手消息里取出 JSON 并校验;失败抛 OutputValidationError(带可读明细)。

    三步:剥围栏 → json.loads → model_validate,各自失败都归一为同一个异常类型,调用方
    无需按失败形态分流;空文本同样视为失败(没有任何内容可解析)。
    """
    text = _strip_fence(message.text_content())
    if not text:
        raise OutputValidationError("输出为空:没有任何内容可解析", errors=["空输出"])
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OutputValidationError(
            f"输出不是合法 JSON:{exc.msg}(第 {exc.lineno} 行第 {exc.colno} 列)",
            errors=[f"json_decode: {exc.msg} at line {exc.lineno} col {exc.colno}"],
        ) from exc
    try:
        return output_type.model_validate(payload)
    except ValidationError as exc:
        details = [_describe(error) for error in exc.errors()]
        raise OutputValidationError(
            "输出不符合 schema:" + "; ".join(details), errors=details
        ) from exc


class StructuredOutputModel(ChatModel):
    """结构化输出包装器(T3-4):塑形 → 调用 → 校验 → 反馈重试。

    组合器(与 `FallbackModel` / `ConcurrencyLimitedModel` 同):profile / provider / settings
    透传,可与它们任意嵌套;降级记录仍能在最外层被 `drain_fallbacks` 取到。

    max_retries 语义:额外重试上限,总调用次数 ≤ max_retries + 1(首查 + 重试);0 表示
    不重试,校验失败当场抛——重试成本由此参数显式封顶,不会静默放大账单。
    """

    def __init__(
        self,
        inner: ChatModel,
        output_type: type[BaseModel],
        *,
        max_retries: int = 2,
    ) -> None:
        if max_retries < 0:
            raise ValueError(f"max_retries 不能为负,收到 {max_retries}")
        super().__init__(profile=inner.profile, provider=inner.provider, settings=inner.settings)
        self.inner = inner
        self.output_type = output_type
        self.max_retries = max_retries
        self.strategy: OutputStrategy = select_strategy(inner.profile)
        self._prompt = output_prompt(output_type, self.strategy)
        self._tools = output_tools(output_type, self.strategy)
        self._retries: list[OutputRetry] = []

    # ------------------------------------------------------------------ 观测口

    def drain_retries(self) -> list[OutputRetry]:
        """取走并清空重试记录(Runner 每次调用后发 output 侧 guardrail 事件)。"""
        pending, self._retries = self._retries, []
        return pending

    # ------------------------------------------------------------------ 入口

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """非流式主路径:注入指令/工具 → 调用 → 校验 → 失败反馈重试。

        成功返回的 message 必已通过 output_type 校验;usage 是逐次调用的合计,attempts 是
        真实调用次数——两者都按「花掉的钱如实上报」口径,不含任何估算。
        """
        conversation = self._with_prompt(messages)
        plan_settings = self._plan_settings(settings)
        plan_tools = [*tools, *self._tools]
        total = Usage()
        attempts = 0
        while True:
            attempts += 1
            response = await self.inner.chat(conversation, plan_tools, plan_settings)
            total = total.merge(response.usage)  # 每次真实调用都算钱,失败的那次也算
            # 中间轮(带工具调用)原样透传:结构化只约束终答
            if response.message.tool_calls and self.strategy != "tool_call":
                return self._with_usage(response, total, attempts)
            candidate = self._final_message(response.message)
            try:
                parse_output(candidate, self.output_type)
            except OutputValidationError as exc:
                if attempts > self.max_retries:
                    raise
                self._retries.append(
                    OutputRetry(attempt=attempts, strategy=self.strategy, errors=exc.errors)
                )
                conversation = [*conversation, candidate, _feedback(exc)]
                continue
            return self._with_usage(
                response.model_copy(update={"message": candidate}), total, attempts
            )

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """流式:增量原样转发,收尾校验一次(已推出的内容撤不回来,所以不重试)。

        策略 C 在流式下直接拒绝:它的实现前提是「看到 final_answer 工具调用再折叠成终答」,
        而增量一旦推出去就已经被调用方看到,折叠不成立。
        """
        if self.strategy == "tool_call":
            raise UnsupportedCapability(
                "结构化输出的 tool-call 策略不支持流式(已推出的工具调用分片无法撤回折叠);"
                "请改用非流式 chat,或换用支持 json_schema / json_object 的模型"
            )
        aggregator = StreamAggregator()
        finish: StreamEvent | None = None
        async for event in self.inner.stream(
            self._with_prompt(messages), [*tools, *self._tools], self._plan_settings(settings)
        ):
            aggregator.feed(event)
            if event.type == "finish":
                finish = event  # 末帧压后:校验通过才放行,免得调用方先看到「完成」再收到异常
                continue
            yield event
        result = aggregator.result()
        if not result.message.tool_calls:  # 中间轮(带工具调用)不校验,结构化只约束终答
            parse_output(result.message, self.output_type)
        if finish is not None:
            yield finish

    # ------------------------------------------------------------------ 内部

    def _with_prompt(self, messages: list[Message]) -> list[Message]:
        if not self._prompt:
            return list(messages)
        # 指令落 system 常量区尾部(关键指令放尾部,§2.10 同一精神)
        return [Message(role="system", content=self._prompt), *messages]

    def _plan_settings(self, settings: ModelSettings) -> ModelSettings:
        """策略 A 把 response_format 并进 settings;其余策略原样返回(不改写调用参数)。"""
        updates: dict[str, Any] = {}
        response_format = response_format_for(self.output_type, self.strategy)
        if response_format is not None:
            updates["response_format"] = response_format
        if updates:
            return settings.model_copy(update=updates)
        return settings

    def _final_message(self, message: Message) -> Message:
        """策略 C:把 final_answer 工具调用折叠成普通助手消息(JSON 原文作 content)。"""
        for call in message.tool_calls:
            if call.name == STRUCTURED_TOOL_NAME:
                return Message(
                    role="assistant",
                    content=call.arguments,
                    thinking=message.thinking,
                    thinking_signature=message.thinking_signature,
                )
        return message

    def _with_usage(self, response: ModelResponse, total: Usage, attempts: int) -> ModelResponse:
        """用量换成逐次累加的总和(重试的每次调用都真实花钱),attempts = 真实调用次数。"""
        return response.model_copy(update={"usage": total, "attempts": attempts})


def drain_output_retries(model: ChatModel) -> list[OutputRetry]:
    """收集包装链上的重试记录(与 `drain_fallbacks` 同一条遍历:`inner` + `segments`)。

    套在 `FallbackModel` 里面时走 `segments`,套在限流 / 回放外面时走 `inner` —— 两条路
    都走通,才不会出现「重试真的发生了,但 trace 里一条记录都没有」。
    """
    records: list[OutputRetry] = []
    for cursor in _walk_models(model):
        drain = getattr(cursor, "drain_retries", None)
        if callable(drain):
            records.extend(drain())
    return records


# ------------------------------------------------------------------ 工具函数


def _strip_fence(text: str) -> str:
    """去掉常见的 ```json 围栏:模型「顺手」加围栏的概率远高于它真想要围栏。"""
    stripped = text.strip()
    if not stripped.startswith(_FENCE_OPEN):
        return stripped
    body = stripped[len(_FENCE_OPEN) :]
    newline = body.find("\n")
    if newline != -1:
        head = body[:newline].strip().lower()
        if head in ("", "json", "json5"):
            body = body[newline + 1 :]
    if body.rstrip().endswith(_FENCE_OPEN):
        body = body.rstrip()[: -len(_FENCE_OPEN)]
    return body.strip()


def _describe(error: Any) -> str:
    """pydantic 错误 dict → 「字段路径: 消息」单行人读格式;loc 为空(<root>)指顶层字段。"""
    location = ".".join(str(item) for item in error.get("loc", ())) or "<root>"
    return f"{location}: {error.get('msg', 'invalid')}"


def _feedback(exc: OutputValidationError) -> Message:
    """校验失败反馈:把错误原样告诉模型,让它自己改(这是重试能成功的关键)。"""
    details = "\n".join(f"- {item}" for item in exc.errors) or f"- {exc}"
    return Message(
        role="user",
        content=(
            "上面的输出不符合要求,校验未通过:\n"
            f"{details}\n"
            "请只输出符合 JSON Schema 的 JSON 对象,不要解释、不要代码围栏。"
        ),
    )
