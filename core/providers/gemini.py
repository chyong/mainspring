"""Gemini 原生方言:generateContent 直连 + JSON Schema 清洗表(T3-2,L 级硬骨头)。

设计说明(动手前 10 行):

1. 硬依赖仍只有 httpx:直连 `{base_url}/v1beta/models/{model}:generateContent`,不引
   google-genai SDK(与 `_openai_compat` / `anthropic` 同策略,T0-1 红线);
2. 鉴权走 `x-goog-api-key` 请求头而不是 `?key=` 查询串:密钥进 URL 会被各级代理与网关
   日志留存,这一条本卡不让步;
3. 角色词表只有 user / model:assistant → model,`role="tool"` → user 侧
   `functionResponse`;Gemini 的 functionResponse 按**函数名**而非 call id 匹配,故出站时
   用 assistant 的 tool_calls 建 call_id → name 映射,映射不上退回 call id —— provider 会
   明确报「unknown function」,比静默错配给一个错工具好;
4. Gemini 不返回工具调用 id:入站按 `call_{uuid}` 补生成,与 OpenAI 兼容层同口径;
5. 思考内容分两路:`parts[].thought == true` 的文本 → `Message.thinking`;
   `thoughtSignature` → `Message.thinking_signature`(Gemini 2.5 工具链要求原样回传,
   与 Anthropic 的 thinking signature 同语义);
6. schema 清洗表(GEMINI_SCHEMA_RULES)是本卡核心:白名单放行 + 逐关键字策略
   (drop / inline / enum)+ 表外关键字一律丢弃——少一条约束只是少一层保护,撞 400 是
   整轮 run 失败;
7. `anyOf: [X, {type: null}]` 折叠成 `type: X` + `nullable: true`:Pydantic 的 `X | None`
   就长这样,原样下发 Gemini 不认,Gemini 侧会当成必填;
8. finishReason 独立词表映射:STOP → stop、MAX_TOKENS → length、
   SAFETY / RECITATION / PROHIBITED_CONTENT / BLOCKLIST → content_filter;
   `promptFeedback.blockReason`(整条请求被拦)同样映射 content_filter 终态,不抛异常——
   §2.4 的 content_filter → run 级 guardrail 终态需要一条正常响应才走得通;
9. 用量:`promptTokenCount → input`、`candidatesTokenCount → output`、
   `cachedContentTokenCount → cache_read`、`thoughtsTokenCount → reasoning`;
   `promptTokenCount` **含** `cachedContentTokenCount`,故进 Usage 前先折减(T3-8 口径归一);
10. Vertex AI 用 `Provider.extra["endpoint_path"]` 覆盖路径模板(项目 / 地域 / 发布者段由
    调用方给),与 T3-1 的网关口径一致:真 OAuth 签名不进 core。

已知限制(如实记录):prompt 侧缓存(create)无对应字段,Gemini 只有隐式命中;`$ref`
只内联本地 `$defs` / `definitions`,远端引用一律丢弃。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from ..errors import MainspringError, ModelAPIError
from ..model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamEvent,
    ToolCallDelta,
    call_with_retry,
    stream_single_retry,
)
from ..types import (
    ImagePart,
    Message,
    ModelFinishReason,
    ModelResponse,
    TextPart,
    ToolCall,
    ToolSpec,
    Usage,
)
from .base import build_provider, default_profile

__all__ = [
    "GEMINI_SCHEMA_RULES",
    "GEMINI_THINKING_BUDGETS",
    "GeminiModel",
    "clean_schema_for_gemini",
    "create_model",
]

# reasoning_effort → thinkingBudget。0 = 显式关闭思考(Gemini 的关闭值)。
GEMINI_THINKING_BUDGETS: dict[str, int] = {
    "minimal": 0,
    "low": 2048,
    "medium": 8192,
    "high": 16384,
}

# ------------------------------------------------------------------ schema 清洗表
# 策略:keep = 原样下发;drop = 丢弃;inline = 就地展开;enum = 改写成 enum。
# 表外关键字一律丢弃——Gemini 对 schema 的容忍度最低,「少一条约束」比「整轮 400」便宜。
GEMINI_SCHEMA_RULES: dict[str, str] = {
    # 结构性关键字
    "type": "keep",
    "properties": "keep",
    "items": "keep",
    "required": "keep",
    "anyOf": "keep",
    "nullable": "keep",
    "propertyOrdering": "keep",
    # 取值与范围
    "enum": "keep",
    "minimum": "keep",
    "maximum": "keep",
    "minItems": "keep",
    "maxItems": "keep",
    "minLength": "keep",
    "maxLength": "keep",
    # 说明性字段
    "description": "keep",
    "title": "keep",
    "format": "keep",
    # 本地引用就地展开,远端引用丢弃
    "$ref": "inline",
    "$defs": "inline",
    "definitions": "inline",
    # const 只能折成单值 enum
    "const": "enum",
    # 明确不支持:丢
    "$schema": "drop",
    "$id": "drop",
    "additionalProperties": "drop",
    "patternProperties": "drop",
    "allOf": "drop",
    "oneOf": "drop",
    "not": "drop",
    "if": "drop",
    "then": "drop",
    "else": "drop",
    "dependencies": "drop",
    "dependentRequired": "drop",
    "examples": "drop",
    "default": "drop",
    "pattern": "drop",
    "exclusiveMinimum": "drop",
    "exclusiveMaximum": "drop",
    "multipleOf": "drop",
    "deprecated": "drop",
}

# finishReason 独立词表 → §2.1 模型级词表。MALFORMED_FUNCTION_CALL 按 stop 落终态:
# 模型想调工具但参数烂了,没有合法调用可回放;若标成 content_filter 会触发 guardrail
# 语义(§2.4),把「模型能力问题」误报成「内容安全问题」。
_FINISH_REASONS: dict[str, ModelFinishReason] = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter",
    "SPII": "content_filter",
    "MALFORMED_FUNCTION_CALL": "stop",
    "OTHER": "stop",
}

# 错误体 error.status → 错误分类标签(T2-9 表)
_ERROR_STATUS: dict[str, str] = {
    "RESOURCE_EXHAUSTED": "rate_limit",
    "UNAVAILABLE": "server_error",
    "INTERNAL": "server_error",
    "DEADLINE_EXCEEDED": "timeout",
    "UNAUTHENTICATED": "auth_error",
    "PERMISSION_DENIED": "auth_error",
    "INVALID_ARGUMENT": "invalid_request",
    "FAILED_PRECONDITION": "invalid_request",
    "NOT_FOUND": "invalid_request",
}


class GeminiModel(ChatModel):
    """Gemini generateContent 方言(T3-2)。

    transport 仅测试注入(httpx.MockTransport);生产路径每次调用自建短生命周期 AsyncClient。
    """

    def __init__(
        self,
        *,
        profile: ModelProfile,
        provider: Provider,
        settings: ModelSettings | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(profile=profile, provider=provider, settings=settings)
        self._transport = transport

    # ------------------------------------------------------------------ 入口

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """非流式入口:整次调用包 call_with_retry;attempts 回填进响应(T2-9 重试可见)。"""
        response, attempts = await call_with_retry(
            lambda: self._chat_once(messages, tools, settings), settings.retry
        )
        return response.model_copy(update={"attempts": attempts})

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """流式(T3-5):首帧前断流允许重来一次,已推流则直接上抛(ADR-003)。"""
        async for event in stream_single_retry(
            lambda: self._stream_once(messages, tools, settings)
        ):
            yield event

    async def _stream_once(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """单次流式尝试(?alt=sse,重试在 stream 层):Gemini 每帧自带 JSON,无 event 行。

        saw_call 跟踪本流是否出现过 functionCall:Gemini 用 STOP 收口工具调用
        (没有 OpenAI 的 tool_calls 档),流式末帧又不带 parts,只能据此反推终态。
        """
        payload = self._build_payload(messages, tools, settings)
        saw_call = False  # 本次流是否见过 functionCall(末帧反推 tool_calls 用)
        try:
            async with (
                self._client(settings) as client,
                client.stream(
                    "POST",
                    f"{self._endpoint()}:streamGenerateContent?alt=sse",
                    json=payload,
                    headers=self._headers(settings),
                ) as response,
            ):
                if response.status_code >= 400:
                    raise self._http_error(response.status_code, await response.aread())
                async for line in response.aiter_lines():
                    frame = line.strip()
                    if not frame or frame.startswith(":") or not frame.startswith("data:"):
                        continue
                    for event in self._parse_stream_frame(frame[len("data:") :].strip()):
                        if event.type == "tool_call":
                            saw_call = True
                        elif event.type == "finish" and saw_call and event.finish_reason == "stop":
                            # Gemini 用 STOP 收口工具调用(不像 OpenAI 有 tool_calls 档),
                            # 流式下末帧不带 parts,只能靠本次流是否见过 functionCall 反推
                            event = event.model_copy(update={"finish_reason": "tool_calls"})
                        yield event
        except httpx.TimeoutException as exc:
            raise self._timeout_error() from exc
        except httpx.HTTPError as exc:
            raise self._network_error(exc) from exc

    # -------------------------------------------------------------- 单次调用

    async def _chat_once(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """非流式单次尝试(无重试;重试语义在 chat 层),HTTP >= 400 转 ModelAPIError。"""
        payload = self._build_payload(messages, tools, settings)
        try:
            async with self._client(settings) as client:
                response = await client.post(
                    self._endpoint(), json=payload, headers=self._headers(settings)
                )
        except httpx.TimeoutException as exc:
            raise self._timeout_error() from exc
        except httpx.HTTPError as exc:
            raise self._network_error(exc) from exc
        if response.status_code >= 400:
            raise self._http_error(response.status_code, response.content)
        return self._parse_response(response.content)

    def _client(self, settings: ModelSettings) -> httpx.AsyncClient:
        """短生命周期客户端:超时取 settings.timeout;transport 仅供测试注入。"""
        return httpx.AsyncClient(timeout=settings.timeout, transport=self._transport)

    def _endpoint(self) -> str:
        """拼接 generateContent 端点;路径模板可被 Provider.extra["endpoint_path"] 覆盖。"""
        if not self.provider.base_url:
            raise MainspringError(
                f"provider {self.provider.name} 缺少 base_url;请配置端点或已知厂商"
            )
        base = self.provider.base_url.rstrip("/")
        # Vertex 的路径含项目 / 地域段,由 Provider.extra 覆盖(真 OAuth 签名不进 core)
        template = str(
            self.provider.extra.get("endpoint_path", "/v1beta/models/{model}:generateContent")
        )
        return f"{base}{template.format(model=self.profile.model)}"

    def _headers(self, settings: ModelSettings) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self.provider.api_key:
            # 密钥走请求头:?key= 会被代理 / 网关日志留存
            headers["x-goog-api-key"] = self.provider.api_key.get_secret_value()
        headers.update(settings.extra_headers)
        return headers

    # ------------------------------------------------------------ payload 构造

    def _build_payload(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> dict[str, Any]:
        """构造 generateContent 请求体;tools 需包一层 functionDeclarations 数组。

        provider.extra 并入 payload 顶层但剔除 endpoint_path——它是路径模板,
        已在 _endpoint 消费,不是请求字段。
        """
        system, contents = _to_gemini_contents(messages)
        payload: dict[str, Any] = {"contents": contents}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": spec.name,
                            "description": spec.description,
                            "parameters": clean_schema_for_gemini(spec.parameters),
                        }
                        for spec in tools
                    ]
                }
            ]
        generation = _generation_config(settings, self.profile)
        if generation:
            payload["generationConfig"] = generation
        payload.update(
            {key: value for key, value in self.provider.extra.items() if key != "endpoint_path"}
        )
        return payload

    # ---------------------------------------------------------------- 响应解析

    def _parse_response(self, content: bytes) -> ModelResponse:
        """非流式响应 → ModelResponse;blocked 请求(空 candidates)在 _parse_candidate 转终态。"""
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("响应不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise self._invalid_response("响应不是 JSON 对象")
        return _parse_candidate(data, self._invalid_response)

    def _parse_stream_frame(self, data: str) -> list[StreamEvent]:
        """单个 SSE data 帧 → StreamEvent 列表:parts 增量、usageMetadata、finishReason
        各自独立产出,同一帧可携带多项。"""
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("SSE 帧不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise self._invalid_response("SSE 帧不是 JSON 对象")

        events: list[StreamEvent] = []
        for index, part in enumerate(_candidate_parts(payload)):
            events.extend(_part_events(part, index))
        usage = payload.get("usageMetadata")
        if isinstance(usage, dict):
            events.append(StreamEvent(type="usage", usage=_parse_usage(usage)))
        candidate = _first_candidate(payload)
        reason = candidate.get("finishReason")
        if reason is not None:
            events.append(
                StreamEvent(type="finish", finish_reason=_map_finish_reason(reason, False))
            )
        return events

    # ---------------------------------------------------------------- 错误映射

    def _http_error(self, status_code: int, body: bytes) -> ModelAPIError:
        detail, label = _classify_error_body(body)
        return ModelAPIError(
            f"模型接口返回 HTTP {status_code}:{detail}",
            provider=self.provider.name,
            model=self.profile.model,
            status_code=status_code,
            error_type=label or _status_type(status_code),
        )

    def _timeout_error(self) -> ModelAPIError:
        return ModelAPIError(
            f"模型调用超时({self.profile.model})",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="timeout",
        )

    def _network_error(self, exc: httpx.HTTPError) -> ModelAPIError:
        return ModelAPIError(
            f"模型接口网络错误:{type(exc).__name__}",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="server_error",
        )

    def _invalid_response(self, detail: str) -> ModelAPIError:
        return ModelAPIError(
            f"模型响应格式异常:{detail}",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="invalid_response",
        )


# ------------------------------------------------------------------ 出站转换


def _to_gemini_contents(messages: list[Message]) -> tuple[str, list[dict[str, Any]]]:
    """messages → (systemInstruction 文本, contents 数组)。

    Gemini 只有 user / model 两种角色,tool 消息落到 user 侧的 functionResponse;
    相邻同角色消息合并,并行 tool_result 因此并进同一条 user content。
    """
    names = {call.id: call.name for message in messages for call in message.tool_calls if call.id}
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            text = message.text_content()
            if text:
                system_parts.append(text)
            continue
        parts = _to_parts(message, names)
        if not parts:
            continue  # 空 parts 出站会被严格端点拒绝
        role = "model" if message.role == "assistant" else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    return "\n\n".join(system_parts), contents


def _to_parts(message: Message, names: dict[str, str]) -> list[dict[str, Any]]:
    """单条消息 → parts;tool 消息按函数名回填 functionResponse(names 由外层建好)。"""
    if message.role == "tool":
        call_id = message.tool_call_id or ""
        name = names.get(call_id) or call_id
        key = "error" if message.tool_is_error else "content"
        # Gemini 的 functionResponse.response 必须是结构体,不能是裸字符串
        return [{"functionResponse": {"name": name, "response": {key: message.text_content()}}}]

    parts: list[dict[str, Any]] = []
    if message.role == "assistant":
        if message.thinking:
            parts.append({"text": message.thinking, "thought": True})
        parts.extend(_content_parts(message))
        parts.extend(
            {"functionCall": {"name": call.name, "args": _load_arguments(call.arguments)}}
            for call in message.tool_calls
        )
        if parts and message.thinking_signature:
            # thoughtSignature 挂在首个 part 上回传(Gemini 2.5 工具链要求)
            parts[0]["thoughtSignature"] = message.thinking_signature
        return parts
    return _content_parts(message)


def _content_parts(message: Message) -> list[dict[str, Any]]:
    """content(str 或 Part 数组)→ text / image parts;空字符串不产出 part(空 parts 会被拒)。"""
    if isinstance(message.content, str):
        return [{"text": message.content}] if message.content else []
    parts: list[dict[str, Any]] = []
    for part in message.content:
        if isinstance(part, TextPart):
            parts.append({"text": part.text})
        elif isinstance(part, ImagePart):
            parts.append(_image_part(part))
    return parts


def _image_part(part: ImagePart) -> dict[str, Any]:
    """图像 Part → Gemini 媒体 part:url 走 fileData,base64 走 inlineData。"""
    if part.url is not None:
        return {"fileData": {"mimeType": part.media_type or "", "fileUri": part.url}}
    return {"inlineData": {"mimeType": part.media_type or "", "data": part.data}}


def _load_arguments(raw: str) -> dict[str, Any]:
    """functionCall.args 是对象;非法 JSON 按空对象出站(参数错误已由工具层回填)。"""
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


# ------------------------------------------------------------------ 入站解析


def _first_candidate(payload: dict[str, Any]) -> dict[str, Any]:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return {}
    first = candidates[0]
    return first if isinstance(first, dict) else {}


def _candidate_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    content = _first_candidate(payload).get("content")
    if not isinstance(content, dict):
        return []
    parts = content.get("parts")
    if not isinstance(parts, list):
        return []
    return [part for part in parts if isinstance(part, dict)]


def _parse_candidate(
    payload: dict[str, Any], invalid: Callable[[str], ModelAPIError]
) -> ModelResponse:
    """candidates → ModelResponse;保持模块级纯函数,错误工厂以参数注入。

    空 candidates 分支:prompt 被整体拦截时 Gemini 不给 candidates 只给
    promptFeedback.blockReason,此处转 content_filter 终态响应而非抛异常——
    §2.4 的 guardrail 终态需要一条正常响应才进得去 run 状态机。
    """
    thinking: list[str] = []
    texts: list[str] = []
    calls: list[ToolCall] = []
    signature: str | None = None
    for part in _candidate_parts(payload):
        if part.get("thought") is True:
            if isinstance(part.get("text"), str):
                thinking.append(part["text"])
        elif isinstance(part.get("text"), str):
            texts.append(part["text"])
        call = part.get("functionCall")
        if isinstance(call, dict):
            calls.append(
                ToolCall(
                    # Gemini 不给工具调用 id,这里补生成(与 OpenAI 兼容层同口径)
                    id=str(call.get("id") or f"call_{uuid.uuid4().hex}"),
                    name=str(call.get("name") or ""),
                    arguments=json.dumps(call.get("args") or {}, ensure_ascii=False),
                )
            )
        if signature is None and isinstance(part.get("thoughtSignature"), str):
            signature = part["thoughtSignature"]

    candidate = _first_candidate(payload)
    if not candidate:
        # 整条请求被拦:candidates 为空 + promptFeedback.blockReason(§2.4 → guardrail 终态)
        block = _block_reason(payload)
        if block is None:
            raise invalid("响应既没有 candidates 也没有 promptFeedback.blockReason")
        return ModelResponse(
            message=Message(role="assistant", content=f"[[内容被拦截]] {block}"),
            usage=_parse_usage(payload.get("usageMetadata")),
            finish_reason="content_filter",
        )

    return ModelResponse(
        message=Message(
            role="assistant",
            content="".join(texts),
            thinking="".join(thinking) or None,
            thinking_signature=signature,
            tool_calls=calls,
        ),
        usage=_parse_usage(payload.get("usageMetadata")),
        finish_reason=_map_finish_reason(candidate.get("finishReason"), bool(calls)),
    )


def _part_events(part: dict[str, Any], index: int) -> list[StreamEvent]:
    """单个 part → StreamEvent 列表;functionCall 每次补生成新 call id(Gemini 不提供 id)。"""
    events: list[StreamEvent] = []
    if part.get("thought") is True and isinstance(part.get("text"), str):
        events.append(StreamEvent(type="thinking", thinking=part["text"]))
    elif isinstance(part.get("text"), str):
        events.append(StreamEvent(type="text", text=part["text"]))
    if isinstance(part.get("thoughtSignature"), str):
        events.append(StreamEvent(type="thinking", signature=part["thoughtSignature"]))
    call = part.get("functionCall")
    if isinstance(call, dict):
        events.append(
            StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(
                    index=index,
                    id=f"call_{uuid.uuid4().hex}",
                    name=str(call.get("name") or ""),
                    arguments=json.dumps(call.get("args") or {}, ensure_ascii=False),
                ),
            )
        )
    return events


def _block_reason(payload: dict[str, Any]) -> str | None:
    feedback = payload.get("promptFeedback")
    if not isinstance(feedback, dict):
        return None
    reason = feedback.get("blockReason")
    return str(reason) if reason is not None else None


def _parse_usage(raw: Any) -> Usage:
    if not isinstance(raw, dict):
        return Usage()
    # 口径归一(T3-8):promptTokenCount 含 cachedContentTokenCount(官方口径明确
    # 「cached tokens are part of the prompt total」),先折减再进 Usage
    return Usage.from_prompt_total(
        prompt_tokens=_as_int(raw.get("promptTokenCount")),
        output_tokens=_as_int(raw.get("candidatesTokenCount")),
        cache_read_tokens=_as_int(raw.get("cachedContentTokenCount")),
        reasoning_tokens=_as_int(raw.get("thoughtsTokenCount")),
    )


def _map_finish_reason(raw: Any, has_tool_calls: bool) -> ModelFinishReason:
    if isinstance(raw, str) and raw in _FINISH_REASONS:
        mapped = _FINISH_REASONS[raw]
        # Gemini 用 STOP 收口「带工具调用」的响应;有调用却没转 tool_calls,循环会把工具丢掉
        if mapped == "stop" and has_tool_calls:
            return "tool_calls"
        return mapped
    # 省略 / 非标准 finishReason:有工具调用按 tool_calls,否则 stop
    return "tool_calls" if has_tool_calls else "stop"


# ------------------------------------------------------------------ 参数辅助


def _generation_config(settings: ModelSettings, profile: ModelProfile) -> dict[str, Any]:
    """ModelSettings → generationConfig(camelCase 逐字段映射),None 值不下发。

    thinkingConfig 仅在 reasoning_effort 已设置且 Profile 声明 supports_reasoning 时
    出现;minimal 档映射 thinkingBudget=0(Gemini 的显式关闭值),其余档位给正预算。
    """
    config: dict[str, Any] = {
        "temperature": settings.temperature,
        "topP": settings.top_p,
        # 三层优先级(§2.3):settings > Profile.max_output_tokens > 端默认
        "maxOutputTokens": settings.max_output_tokens or profile.max_output_tokens,
        "stopSequences": settings.stop or None,
    }
    if settings.reasoning_effort is not None and profile.supports_reasoning:
        config["thinkingConfig"] = {
            "thinkingBudget": GEMINI_THINKING_BUDGETS[settings.reasoning_effort],
            "includeThoughts": True,
        }
    return {key: value for key, value in config.items() if value is not None}


# ------------------------------------------------------------------ schema 清洗


def clean_schema_for_gemini(schema: dict[str, Any]) -> dict[str, Any]:
    """按 GEMINI_SCHEMA_RULES 收缩 schema:白名单放行、单值折叠、未知关键字丢弃。

    返回新对象,不修改入参(同一 ToolSpec 可能被多个方言复用)。
    """
    cleaned = _clean_node(schema, _local_defs(schema), depth=0)
    return cleaned if isinstance(cleaned, dict) else {}


def _local_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """收集本地 $defs / definitions 作为 $ref 内联表;远端引用不在取材范围。"""
    defs: dict[str, Any] = {}
    for key in ("$defs", "definitions"):
        block = schema.get(key)
        if isinstance(block, dict):
            defs.update({name: value for name, value in block.items() if isinstance(value, dict)})
    return defs


def _clean_node(node: Any, defs: dict[str, Any], *, depth: int) -> Any:
    """递归清洗单个 schema 节点:先内联 $ref,再按 GEMINI_SCHEMA_RULES 过滤关键字。

    depth 上限防循环引用炸栈;JSON Schema 的类型数组折成单类型 + nullable
    (Gemini 不认 "type": ["x", "null"] 的多类型写法)。
    """
    if depth > 16:  # 递归引用保护:超出深度按空对象处理
        return {}
    if isinstance(node, list):
        return [_clean_node(item, defs, depth=depth + 1) for item in node]
    if not isinstance(node, dict):
        return node

    node = _resolve_ref(node, defs, depth)
    result: dict[str, Any] = {}
    for key, value in _collapse_nullable_any_of(node).items():
        policy = GEMINI_SCHEMA_RULES.get(key, "drop")
        if policy in ("drop", "inline"):
            continue
        if policy == "enum":
            result["enum"] = [value]  # const → 单值 enum
            continue
        if key == "properties" and isinstance(value, dict):
            result[key] = {
                name: _clean_node(item, defs, depth=depth + 1) for name, item in value.items()
            }
        elif key in ("items", "anyOf"):
            result[key] = _clean_node(value, defs, depth=depth + 1)
        else:
            result[key] = value

    raw_type = result.get("type")
    if isinstance(raw_type, list):
        # JSON Schema 的类型数组 → 单类型 + nullable
        types = [item for item in raw_type if item != "null"]
        result["type"] = types[0] if types else "string"
        if len(types) != len(raw_type):
            result["nullable"] = True
    return result


def _resolve_ref(node: dict[str, Any], defs: dict[str, Any], depth: int) -> dict[str, Any]:
    """内联本地 $ref(#/$defs/X 或 #/definitions/X);远端引用按空对象丢。"""
    ref = node.get("$ref")
    if not isinstance(ref, str):
        return node
    target = defs.get(ref.rsplit("/", 1)[-1])
    rest = {key: value for key, value in node.items() if key != "$ref"}
    if target is None:
        return rest
    inlined = _clean_node(target, defs, depth=depth + 1)
    merged: dict[str, Any] = dict(inlined) if isinstance(inlined, dict) else {}
    merged.update(rest)
    return merged


def _collapse_nullable_any_of(node: dict[str, Any]) -> dict[str, Any]:
    """`anyOf: [X, {type: null}]` → `X` + `nullable: true`(Pydantic 的 `X | None` 形态)。"""
    branches = node.get("anyOf")
    if not isinstance(branches, list) or len(branches) != 2:
        return node
    nulls = [item for item in branches if isinstance(item, dict) and item.get("type") == "null"]
    others = [
        item for item in branches if not (isinstance(item, dict) and item.get("type") == "null")
    ]
    if len(nulls) != 1 or len(others) != 1 or not isinstance(others[0], dict):
        return node
    inner = dict(others[0])
    inner.setdefault("nullable", True)
    for key, value in node.items():
        if key == "anyOf":
            continue
        inner.setdefault(key, value)
    for key in ("description", "title"):
        if key in node:  # 外层说明字段优先,不被内层覆盖
            inner[key] = node[key]
    return inner


# ------------------------------------------------------------------ 错误辅助


def _status_type(status_code: int) -> str:
    if status_code == 429:
        return "rate_limit"
    if status_code in (401, 403):
        return "auth_error"
    if status_code in (400, 404, 413, 422):
        return "invalid_request"
    return "server_error" if status_code >= 500 else "unknown"


def _classify_error_body(body: bytes) -> tuple[str, str | None]:
    """错误体 → (可读摘要, 分类标签);只留可定位信息,绝不回显密钥。"""
    text = body.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return (text[:400] if text else "(空响应体)", None)
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return (text[:400], None)
    message = error.get("message")
    return (
        str(message)[:400] if message else text[:400],
        _ERROR_STATUS.get(str(error.get("status"))),
    )


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ 装配入口


def create_model(
    model: str = "gemini-2.5-flash",
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> GeminiModel:
    """构建 Gemini 方言实例;Vertex AI 用 extra={"endpoint_path": ...} 覆盖路径。"""
    return GeminiModel(
        profile=profile or default_profile("gemini", model),
        provider=build_provider("gemini", api_key=api_key, base_url=base_url),
        settings=settings,
        transport=transport,
    )
