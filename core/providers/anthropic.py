"""Anthropic 原生方言:Messages API 直连(T3-1,L 级硬骨头)。

设计说明(动手前 10 行):

1. 硬依赖仍只有 httpx:直连 `{base_url}/v1/messages`,不引 anthropic SDK——与
   `_openai_compat` 同策略(T0-1 core 依赖红线),也让方言层能在 CI 里用 MockTransport
   全量覆盖,不必把厂商 SDK 拖进测试依赖;
2. 鉴权 / 端点全部来自 Provider(T1-3):同一实现换 `base_url` + `extra_headers` 即可接
   Bedrock / Vertex 前置网关或自建代理,零代码改动(真 AWS SigV4 / GCP OAuth 需要厂商
   SDK,不进 core,由网关或 extras 承担——本卡边界);
3. `system` 必须从 messages 里提出来单独成**块数组**,并在尾块打 `cache_control`
   (本卡硬骨头):Anthropic 是「前缀缓存」,断点放在静态前缀末尾即可覆盖 system 段,
   tools 尾块另打一个,两段常量区各自可命中;
4. thinking blocks ↔ `Message.thinking` / `Message.thinking_signature` 双向转换:
   出站按 §2.1 规范序 thinking → text → tool_use 重排,入站把多个 thinking block 的文本
   拼接、签名取首个非空值(§2.1 词汇表只有一个签名字段,多块场景如实记为已知限制);
5. 无签名的思考文本一律不回传(非 Anthropic 来源的 reasoning_content 进来也不出站);
6. 角色合并:Anthropic 要求 user / assistant 交替,`role="tool"` 的消息转成 user 侧的
   `tool_result` 块,连续同角色消息合并成一条(多个并行 tool_result 自然并进同一条);
7. `stop_reason` 独立词表映射到 §2.1 模型级词表:`tool_use → tool_calls`、
   `max_tokens → length`、`refusal → content_filter`、`end_turn / stop_sequence /
   pause_turn → stop`;
8. 用量四字段:`cache_creation_input_tokens` / `cache_read_input_tokens` 直接进 Usage 的
   cache_creation / cache_read(T3-8 从这里读命中率);
9. 流式按 SSE 的 `event:` + `data:` 双行解析,`input_json_delta` 累积成工具参数,
   `signature_delta` 累积成 thinking_signature,`message_delta` 带末帧 stop_reason 与输出用量;
10. 非流式包 `call_with_retry`(与 OpenAI 兼容层同口径);流式包 `stream_single_retry`
    (T3-5)——首帧前断流重来一次,已推流则上抛(ADR-003)。

已知限制(如实记录,不掩盖):多个 thinking block 时只保留首个签名;`redacted_thinking`
块不入词汇表,出站时丢弃。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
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

__all__ = ["ANTHROPIC_VERSION", "THINKING_BUDGETS", "AnthropicModel", "create_model"]

# Anthropic 版本头:官方要求显式声明,Provider.api_version 可覆盖(网关常需固定旧版)
ANTHROPIC_VERSION = "2023-06-01"

# reasoning_effort 档位 → thinking budget_tokens。Anthropic 要求 max_tokens > budget,
# 故 _build_payload 里会保证 max_tokens 至少比 budget 多出一段输出空间。
THINKING_BUDGETS: dict[str, int] = {"minimal": 1024, "low": 2048, "medium": 4096, "high": 8192}

# stop_reason 独立词表 → §2.1 模型级词表
_STOP_REASONS: dict[str, ModelFinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "refusal": "content_filter",
    "pause_turn": "stop",
}

# 错误体 error.type → 错误分类标签(T2-9 表);未知按状态码兜底
_ERROR_TYPES: dict[str, str] = {
    "rate_limit_error": "rate_limit",
    "overloaded_error": "server_error",
    "api_error": "server_error",
    "timeout_error": "timeout",
    "authentication_error": "auth_error",
    "permission_error": "auth_error",
    "invalid_request_error": "invalid_request",
    "not_found_error": "invalid_request",
    "request_too_large": "invalid_request",
}


class AnthropicModel(ChatModel):
    """Anthropic Messages API 方言(T3-1)。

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
        """单次流式尝试(重试在 stream 层):Anthropic SSE 以 event: + data: 成对出现。

        event_name 每消费一个 data 帧即清空;事件名缺帧时 _parse_stream_event 会
        回退到 payload["type"] 判定,两种来源同权。
        """
        payload = self._build_payload(messages, tools, settings, stream=True)
        try:
            async with (
                self._client(settings) as client,
                client.stream(
                    "POST", self._endpoint(), json=payload, headers=self._headers(settings)
                ) as response,
            ):
                if response.status_code >= 400:
                    body = await response.aread()
                    raise self._http_error(response.status_code, body)
                event_name = ""
                async for line in response.aiter_lines():
                    frame = line.strip()
                    if not frame or frame.startswith(":"):
                        continue  # 空行 / keepalive
                    if frame.startswith("event:"):
                        event_name = frame[len("event:") :].strip()
                        continue
                    if not frame.startswith("data:"):
                        continue  # id: / retry: 等控制行
                    for event in self._parse_stream_event(
                        event_name, frame[len("data:") :].strip()
                    ):
                        yield event
                    event_name = ""
        except httpx.TimeoutException as exc:
            raise self._timeout_error() from exc
        except httpx.HTTPError as exc:
            raise self._network_error(exc) from exc

    # -------------------------------------------------------------- 单次调用

    async def _chat_once(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """非流式单次尝试(无重试;重试语义在 chat 层),HTTP >= 400 转 ModelAPIError。"""
        payload = self._build_payload(messages, tools, settings, stream=False)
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
        """拼接 {base_url}/v1/messages;base_url 缺失报配置错误,不拼出坏 URL。"""
        if not self.provider.base_url:
            raise MainspringError(
                f"provider {self.provider.name} 缺少 base_url;请配置端点或已知厂商"
            )
        return f"{self.provider.base_url.rstrip('/')}/v1/messages"

    def _headers(self, settings: ModelSettings) -> dict[str, str]:
        """x-api-key + anthropic-version;版本取 Provider.api_version,缺省用内置值。

        网关 / Bedrock 前置代理的额外鉴权头经 settings.extra_headers 注入——
        SigV4 / OAuth 签名不进 core(T3-1 边界),由网关或 extras 承担。
        """
        headers = {
            "content-type": "application/json",
            "anthropic-version": self.provider.api_version or ANTHROPIC_VERSION,
        }
        if self.provider.api_key:
            headers["x-api-key"] = self.provider.api_key.get_secret_value()
        headers.update(settings.extra_headers)
        return headers

    # ------------------------------------------------------------ payload 构造

    def _build_payload(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        settings: ModelSettings,
        *,
        stream: bool,
    ) -> dict[str, Any]:
        cache = settings.cache_hint and self.profile.supports_prompt_cache
        system, converted = _to_anthropic_messages(messages, cache=cache)
        budget = _thinking_budget(settings, self.profile)
        max_tokens = _max_tokens(settings, self.profile, budget)

        payload: dict[str, Any] = {
            "model": self.profile.model,
            "messages": converted,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "input_schema": spec.parameters,
                }
                for spec in tools
            ]
            if cache:
                # 断点打在 tools 尾部:tools 与 system 是两段常量区,各打一个断点各自可命中
                payload["tools"][-1]["cache_control"] = {"type": "ephemeral"}
        if budget is not None:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}

        optional: dict[str, Any] = {
            "temperature": settings.temperature,
            "top_p": settings.top_p,
            "stop_sequences": settings.stop or None,
            "tool_choice": _tool_choice(settings.tool_choice),
        }
        payload.update({key: value for key, value in optional.items() if value is not None})
        payload.update(self.provider.extra)  # 方言逃逸口,最后覆盖
        return payload

    # ---------------------------------------------------------------- 响应解析

    def _parse_response(self, content: bytes) -> ModelResponse:
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("响应不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise self._invalid_response("响应不是 JSON 对象")
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise self._invalid_response("响应缺少 content 块数组")

        thinking: list[str] = []
        signature: str | None = None
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "thinking":
                if isinstance(block.get("thinking"), str):
                    thinking.append(block["thinking"])
                if signature is None and isinstance(block.get("signature"), str):
                    signature = block["signature"]
            elif kind == "text":
                if isinstance(block.get("text"), str):
                    texts.append(block["text"])
            elif kind == "tool_use":
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or f"call_{uuid.uuid4().hex}"),
                        name=str(block.get("name") or ""),
                        arguments=_dump_arguments(block.get("input")),
                    )
                )
            # 其余块类型(redacted_thinking 等)不入词汇表,跳过

        return ModelResponse(
            message=Message(
                role="assistant",
                content="".join(texts),
                thinking="".join(thinking) or None,
                thinking_signature=signature,
                tool_calls=calls,
            ),
            usage=_parse_usage(data.get("usage")),
            finish_reason=_map_stop_reason(data.get("stop_reason"), bool(calls)),
        )

    def _parse_stream_event(self, event_name: str, data: str) -> list[StreamEvent]:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("SSE 帧不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise self._invalid_response("SSE 帧不是 JSON 对象")

        if event_name == "error" or payload.get("type") == "error":
            raise self._stream_error(payload)

        events: list[StreamEvent] = []
        kind = payload.get("type") or event_name
        if kind == "message_start":
            message = payload.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                events.append(StreamEvent(type="usage", usage=_parse_usage(usage)))
        elif kind == "content_block_start":
            index = _as_int(payload.get("index"))
            block = payload.get("content_block")
            if isinstance(block, dict) and block.get("type") == "tool_use":
                events.append(
                    StreamEvent(
                        type="tool_call",
                        tool_call=ToolCallDelta(
                            index=index,
                            id=str(block.get("id") or f"call_{uuid.uuid4().hex}"),
                            name=str(block.get("name") or ""),
                            arguments="",
                        ),
                    )
                )
        elif kind == "content_block_delta":
            index = _as_int(payload.get("index"))
            delta = payload.get("delta")
            if isinstance(delta, dict):
                events.extend(_delta_events(index, delta))
        elif kind == "message_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason") is not None:
                events.append(
                    StreamEvent(
                        type="finish", finish_reason=_map_stop_reason(delta["stop_reason"], False)
                    )
                )
            usage = payload.get("usage")
            if isinstance(usage, dict):
                events.append(StreamEvent(type="usage", usage=_parse_usage(usage)))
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

    def _stream_error(self, payload: dict[str, Any]) -> ModelAPIError:
        """流中途的 error 事件 → ModelAPIError:SSE 连接早已 200,错误只经事件到达,
        不能指望 HTTP 状态码;error.type 仍查 _ERROR_TYPES 决定可重试性。"""
        error = payload.get("error")
        kind = error.get("type") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        return ModelAPIError(
            f"流式响应返回错误:{message or kind or '未知错误'}",
            provider=self.provider.name,
            model=self.profile.model,
            error_type=_ERROR_TYPES.get(str(kind), "server_error"),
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


def _to_anthropic_messages(
    messages: list[Message], *, cache: bool
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """messages → (system 块数组, 交替的 messages)。

    system 从消息流里提出来单独成数组(Anthropic 硬要求),尾块按需打 cache_control;
    相邻同角色消息合并(并行 tool_result 因此并进同一条 user 消息)。
    """
    system: list[dict[str, Any]] = []
    converted: list[dict[str, Any]] = []
    for message in messages:
        if message.role == "system":
            text = message.text_content()
            if text:
                system.append({"type": "text", "text": text})
            continue
        blocks = _to_content_blocks(message)
        if not blocks:
            continue  # 空消息出站会被严格端点拒绝,直接略过
        role = "assistant" if message.role == "assistant" else "user"
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": blocks})
    if cache and system:
        system[-1]["cache_control"] = {"type": "ephemeral"}
    return system, converted


def _to_content_blocks(message: Message) -> list[dict[str, Any]]:
    """单条消息 → content 块(§2.1 规范序:thinking → text → tool_use)。"""
    if message.role == "tool":
        # tool_result 必须挂在 user 侧,且 tool_use_id 与 assistant 的 tool_use 一一对应
        block: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": message.tool_call_id or "",
            "content": [{"type": "text", "text": message.text_content()}],
        }
        if message.tool_is_error:
            block["is_error"] = True
        return [block]

    blocks: list[dict[str, Any]] = []
    if message.role == "assistant":
        # 无签名的思考文本一律不回传(非 Anthropic 来源的 reasoning 不出站)
        if message.thinking and message.thinking_signature:
            blocks.append(
                {
                    "type": "thinking",
                    "thinking": message.thinking,
                    "signature": message.thinking_signature,
                }
            )
        blocks.extend(_content_parts(message))
        blocks.extend(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": _load_arguments(call.arguments),
            }
            for call in message.tool_calls
        )
        return blocks
    blocks.extend(_content_parts(message))
    return blocks


def _content_parts(message: Message) -> list[dict[str, Any]]:
    """content(str 或 Part 数组)→ text / image 块;空字符串不产出块(空块会被端点拒)。"""
    if isinstance(message.content, str):
        return [{"type": "text", "text": message.content}] if message.content else []
    parts: list[dict[str, Any]] = []
    for part in message.content:
        if isinstance(part, TextPart):
            parts.append({"type": "text", "text": part.text})
        elif isinstance(part, ImagePart):
            parts.append(_image_block(part))
    return parts


def _image_block(part: ImagePart) -> dict[str, Any]:
    """图像 Part → Anthropic source 块:url 与 base64 是两种 source 形状,不互转。"""
    if part.url is not None:
        return {"type": "image", "source": {"type": "url", "url": part.url}}
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": part.media_type, "data": part.data},
    }


def _load_arguments(raw: str) -> dict[str, Any]:
    """tool_call.arguments(模型产出的 JSON 原文)→ tool_use.input 对象。

    非法 JSON 按空对象出站:该调用的参数错误已由工具层回填给模型,这里再抛只会让整步失败。
    """
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dump_arguments(value: Any) -> str:
    """tool_use.input → arguments 原文(非对象按空对象处理,与出站对称)。"""
    return json.dumps(value if isinstance(value, dict) else {}, ensure_ascii=False)


# ------------------------------------------------------------------ 参数辅助


def _thinking_budget(settings: ModelSettings, profile: ModelProfile) -> int | None:
    """reasoning_effort → thinking budget;Profile 不支持 reasoning 时不开 thinking。"""
    if settings.reasoning_effort is None or not profile.supports_reasoning:
        return None
    return THINKING_BUDGETS[settings.reasoning_effort]


def _max_tokens(settings: ModelSettings, profile: ModelProfile, budget: int | None) -> int:
    """三层优先级(§2.3)+ Anthropic 硬约束:max_tokens 必须大于 thinking budget。"""
    resolved = settings.max_output_tokens or profile.max_output_tokens or 4096
    if budget is not None and resolved <= budget:
        return budget + 1024
    return resolved


def _tool_choice(raw: Any) -> dict[str, Any] | None:
    """公共 tool_choice 词表 → Anthropic 形状(required 对应 any,指定工具走 tool)。"""
    if raw is None:
        return None
    if raw == "auto":
        return {"type": "auto"}
    if raw == "none":
        return {"type": "none"}
    if raw == "required":
        return {"type": "any"}
    return {"type": "tool", "name": str(raw)}


def _delta_events(index: int, delta: dict[str, Any]) -> list[StreamEvent]:
    """content_block_delta 的 delta → StreamEvent;四种 delta 各对应一种事件,未知类型忽略。"""
    kind = delta.get("type")
    if kind == "text_delta" and isinstance(delta.get("text"), str):
        return [StreamEvent(type="text", text=delta["text"])]
    if kind == "thinking_delta" and isinstance(delta.get("thinking"), str):
        return [StreamEvent(type="thinking", thinking=delta["thinking"])]
    if kind == "signature_delta" and isinstance(delta.get("signature"), str):
        return [StreamEvent(type="thinking", signature=delta["signature"])]
    if kind == "input_json_delta" and isinstance(delta.get("partial_json"), str):
        return [
            StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(index=index, arguments=delta["partial_json"]),
            )
        ]
    return []


def _parse_usage(raw: Any) -> Usage:
    """usage → Usage;Anthropic 的 input_tokens 不含缓存读 / 写(独立字段分列),
    四字段直接平移——不走 _openai_compat 的 from_prompt_total 折减(那是 OpenAI 口径:
    prompt_tokens 含命中部分)。T3-8 的命中率直接从这里读。"""
    if not isinstance(raw, dict):
        return Usage()
    return Usage(
        input_tokens=_as_int(raw.get("input_tokens")),
        output_tokens=_as_int(raw.get("output_tokens")),
        cache_creation_tokens=_as_int(raw.get("cache_creation_input_tokens")),
        cache_read_tokens=_as_int(raw.get("cache_read_input_tokens")),
    )


def _map_stop_reason(raw: Any, has_tool_calls: bool) -> ModelFinishReason:
    if isinstance(raw, str) and raw in _STOP_REASONS:
        return _STOP_REASONS[raw]
    # 兼容端点省略 stop_reason:有工具调用按 tool_calls,否则 stop
    return "tool_calls" if has_tool_calls else "stop"


def _status_type(status_code: int) -> str:
    if status_code == 429:
        return "rate_limit"
    if status_code in (401, 403):
        return "auth_error"
    if status_code in (400, 404, 413, 422):
        return "invalid_request"
    return "server_error" if status_code >= 500 else "unknown"


def _classify_error_body(body: bytes) -> tuple[str, str | None]:
    """错误体 → (可读摘要, 分类标签)。只留可定位信息,绝不回显密钥。"""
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
        _ERROR_TYPES.get(str(error.get("type"))),
    )


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ 装配入口


def create_model(
    model: str = "claude-sonnet-4-5",
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    api_version: str | None = None,
    settings: ModelSettings | None = None,
    profile: ModelProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AnthropicModel:
    """构建 Anthropic 方言实例;Bedrock / Vertex 前置网关只换 base_url 与 extra_headers。"""
    return AnthropicModel(
        profile=profile or default_profile("anthropic", model),
        provider=build_provider(
            "anthropic", api_key=api_key, base_url=base_url, api_version=api_version
        ),
        settings=settings,
        transport=transport,
    )
