"""OpenAI 兼容方言基类:一份实现覆盖 10+ 厂商(T1-4,L 级硬骨头)。

设计说明(动手前 10 行):

1. 硬依赖仅 httpx,直连 `/chat/completions`,不引 OpenAI SDK(T0-1 core 依赖红线);
2. 端点 / 密钥全部来自 Provider(T1-3),方言实现不知道厂商名——换厂商零代码改动;
3. 非流式与 SSE 流式走同一 payload 构造与消息转换,只有 `stream` 标志与响应解析不同;
4. 流式输出 provider 层 `StreamEvent` 增量,聚合责任在 model.StreamAggregator(T1-2)——
   本模块不组装完整响应,避免与 Runner 的运行层聚合重复;
5. SSE 边界:keepalive 注释行(`:`)、空行、`[DONE]`、空 choices 的 usage 帧、
   非 JSON 帧(明确报 invalid_response,不静默吞掉);
6. 工具调用分片(id / name / arguments)原样下传,缺 id 时由聚合层 / 本层补生成;
7. reasoning 字段按厂商键名表提取到 Message.thinking,用量 reasoning_tokens 进 Usage;
   thinking 默认不回传模型(T3-9),出站消息不带 reasoning 字段;`ModelSettings.replay_thinking`
   打开才回传(自建端点需要思考透传时用),字段名与入站键名表同源;
8. HTTP 错误统一映射 ModelAPIError(error_type 决定可重试性,见 core/errors.py);
9. 非流式调用包 `call_with_retry`(T1-2);流式包 `stream_single_retry`(T3-5)——首帧前断流
   重来一次,已推出内容则直接上抛,不做断点续传(v1)。两条路径的网络 / 超时异常统一映射
   为 ModelAPIError,error_type 供降级判定;
10. 多模态 v1 仅图像输入:base64 Part 拼 data URL,url Part 直传;
11. 缓存命中(T3-8):`prompt_tokens` 含命中缓存的部分,进 Usage 前先折减成
    「input_tokens = 未命中」——命中数的键名位置各家不同(标准 `prompt_tokens_details.
    cached_tokens` / 顶层 `cached_tokens` / DeepSeek `prompt_cache_hit_tokens`),统一在
    `_cache_read_tokens` 里认全。本层不打断缓存:常量(system + tools)顺序由上层保证,
    方言层只做「不改写、不重排」。

厂商薄配置(openai / deepseek / qwen / moonshot / glm / ollama,及 T3-12 的
volcengine / hunyuan / minimax / baichuan / stepfun)只提供默认模型、Provider 构建
与 Profile,共用本模块。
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
from ..types import ImagePart, Message, ModelResponse, TextPart, ToolCall, ToolSpec, Usage

__all__ = ["CACHE_READ_KEYS", "REASONING_CONTENT_KEYS", "OpenAICompatibleModel"]

# reasoning 文本字段键名表(2026-10-30 冻结为夹具,T3-12 矩阵继续扩充):
#   DeepSeek / Qwen / GLM / Kimi / 豆包 → reasoning_content
#   部分兼容端点 → reasoning / thinking
REASONING_CONTENT_KEYS: tuple[str, ...] = ("reasoning_content", "reasoning", "thinking")

# 缓存命中数的键名表(T3-8):嵌套位与 usage 顶层都会查,厂商放哪一层都接得住
CACHE_READ_KEYS: tuple[str, ...] = ("cached_tokens", "prompt_cache_hit_tokens")

# 模型级 finish_reason 白名单(§2.1);其余值一律按 stop / tool_calls 兜底
_KNOWN_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter"})


class OpenAICompatibleModel(ChatModel):
    """OpenAI `/chat/completions` 兼容方言(T1-4)。

    transport 仅测试注入(httpx.MockTransport);生产路径每次调用自建短生命周期
    AsyncClient,避免未关闭连接池的悬挂资源。

    子类(各厂商薄配置)不覆写任何方法:厂商差异全部落在 Provider(端点 / 密钥 /
    extra 逃逸口)与 ModelProfile(能力画像)两份数据上;键名差异(reasoning 文本、
    缓存命中数)由本层的键名表认全。新厂商若超出该形态,应另起原生方言而不是在此
    堆 if-else。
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
        """非流式入口:整次调用包 call_with_retry,退避策略见 settings.retry(T1-2)。"""
        response, attempts = await call_with_retry(
            lambda: self._chat_once(messages, tools, settings), settings.retry
        )
        # 尝试次数回填进响应:T2-9「重试可见」,Runner 据此写 llm_call.payload.attempts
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
        """单次流式尝试(重试在 stream 层):逐行解析 SSE,产出 StreamEvent 增量。

        只认 data: 行;空行 / `:` keepalive 与 event: / id: 等控制行跳过,`[DONE]` 终止。
        HTTP >= 400 先读出响应体再报错,错误信息里带得上厂商返回的原始摘要。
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
                async for line in response.aiter_lines():
                    frame = line.strip()
                    if not frame or frame.startswith(":"):
                        continue  # 空行 / keepalive 注释行
                    if not frame.startswith("data:"):
                        continue  # event: / id: 等 SSE 控制行
                    data = frame[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    for event in self._parse_stream_frame(data):
                        yield event
        except httpx.TimeoutException as exc:
            # 与非流式同口径映射(§errors):ADR-003 的「首字节前失败可降级」依赖 error_type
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
        """拼接 {base_url}/chat/completions;base_url 缺失报配置错误,不拼出坏 URL。"""
        if not self.provider.base_url:
            raise MainspringError(
                f"provider {self.provider.name} 缺少 base_url;请配置端点或使用已知厂商"
            )
        return f"{self.provider.base_url.rstrip('/')}/chat/completions"

    def _headers(self, settings: ModelSettings) -> dict[str, str]:
        """Bearer 鉴权 + settings.extra_headers;无 api_key(如 Ollama)时不带 Authorization 头。"""
        headers = {"Content-Type": "application/json"}
        if self.provider.api_key:
            headers["Authorization"] = f"Bearer {self.provider.api_key.get_secret_value()}"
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
        """构造请求体(流式 / 非流式共用,只差 stream 标志与 stream_options)。

        不变量:可选参数仅非 None 时下发——None 与「显式 null」对厂商语义不同,
        统一省略让厂商走自家默认;provider.extra 最后展开,作为方言逃逸口可覆盖
        之前任何字段(top_k / thinking 等厂商私有参数由此进入)。
        """
        payload: dict[str, Any] = {
            "model": self.profile.model,
            "messages": [
                _to_openai_message(message, replay_thinking=settings.replay_thinking)
                for message in messages
            ],
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": spec.parameters,
                        **({"strict": True} if spec.strict else {}),
                    },
                }
                for spec in tools
            ]
        optional: dict[str, Any] = {
            "temperature": settings.temperature,
            "top_p": settings.top_p,
            # 三层优先级(§2.3):settings > Profile.max_output_tokens > provider 端默认
            "max_tokens": settings.max_output_tokens or self.profile.max_output_tokens,
            "stop": settings.stop or None,
            "seed": settings.seed,
            "tool_choice": settings.tool_choice,
            "parallel_tool_calls": settings.parallel_tool_calls,
            "response_format": settings.response_format,
            "reasoning_effort": settings.reasoning_effort,
        }
        payload.update({key: value for key, value in optional.items() if value is not None})
        # 方言逃逸口(top_k / num_ctx 等),最后覆盖,允许用户强制覆盖公共字段
        payload.update(self.provider.extra)
        return payload

    # ---------------------------------------------------------------- 响应解析

    def _parse_response(self, content: bytes) -> ModelResponse:
        """非流式响应 → ModelResponse;结构不符一律报 invalid_response,不猜字段。

        tool_call 缺 id 时补生成 call_{uuid}(部分兼容端点不回 id),保证调用方拿到
        合法 ToolCall,而不是在工具执行环节撞上空 id。
        """
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("响应不是合法 JSON") from exc
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise self._invalid_response("响应缺少 choices")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message")
        if not isinstance(message, dict):
            raise self._invalid_response("响应缺少 message")

        calls = [
            ToolCall(
                id=call.get("id") or f"call_{uuid.uuid4().hex}",
                name=(call.get("function") or {}).get("name") or "",
                arguments=(call.get("function") or {}).get("arguments") or "",
            )
            for call in message.get("tool_calls") or []
            if isinstance(call, dict) and isinstance(call.get("function"), dict)
        ]
        return ModelResponse(
            message=Message(
                role="assistant",
                content=_flatten_content(message.get("content")),
                thinking=_extract_reasoning(message),
                tool_calls=calls,
            ),
            usage=_parse_usage(data.get("usage")),
            finish_reason=_map_finish_reason(choice.get("finish_reason"), bool(calls)),
        )

    def _parse_stream_frame(self, data: str) -> list[StreamEvent]:
        """单个 SSE data 帧 → StreamEvent 列表(可能为空,也可能一帧多事件)。

        一帧可同时携带:usage(部分厂商只在无 choices 的独立帧给用量)、thinking /
        文本增量、工具调用分片与 finish;逐 choice 解析,形状异常的 choice 跳过。
        """
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise self._invalid_response("SSE 帧不是合法 JSON") from exc
        if not isinstance(payload, dict):
            raise self._invalid_response("SSE 帧不是 JSON 对象")

        events: list[StreamEvent] = []
        usage = payload.get("usage")
        if isinstance(usage, dict):
            # 空 choices 的 usage 帧(部分厂商仅此帧带用量)
            events.append(StreamEvent(type="usage", usage=_parse_usage(usage)))

        choices = payload.get("choices") or []
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                continue
            reasoning = _extract_reasoning(delta)
            if reasoning:
                events.append(StreamEvent(type="thinking", thinking=reasoning))
            text = _flatten_content(delta.get("content"))
            if text:
                events.append(StreamEvent(type="text", text=text))
            for index, call in enumerate(delta.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                events.append(
                    StreamEvent(
                        type="tool_call",
                        tool_call=ToolCallDelta(
                            index=call.get("index", index),
                            id=call.get("id"),
                            name=function.get("name"),
                            arguments=function.get("arguments"),
                        ),
                    )
                )
            finish_reason = choice.get("finish_reason")
            if finish_reason is not None:
                events.append(
                    StreamEvent(
                        type="finish",
                        finish_reason=_map_finish_reason(finish_reason, False),
                    )
                )
        return events

    # ---------------------------------------------------------------- 错误映射

    def _http_error(self, status_code: int, body: bytes) -> ModelAPIError:
        """HTTP 状态码 → ModelAPIError;error_type 决定重试 / 降级路径(core/errors.py 分类表)。"""
        error_type = {
            429: "rate_limit",
            401: "auth_error",
            403: "auth_error",
            408: "timeout",
            400: "invalid_request",
            404: "invalid_request",
            422: "invalid_request",
        }.get(status_code, "server_error" if status_code >= 500 else "unknown")
        return ModelAPIError(
            f"模型接口返回 HTTP {status_code}:{_safe_error_body(body)}",
            provider=self.provider.name,
            model=self.profile.model,
            status_code=status_code,
            error_type=error_type,
        )

    def _timeout_error(self) -> ModelAPIError:
        return ModelAPIError(
            f"模型调用超时({self.profile.model})",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="timeout",
        )

    def _network_error(self, exc: httpx.HTTPError) -> ModelAPIError:
        """连接层异常按 server_error 上报:分类表把它与 5xx 同归「可退避重试」通道。"""
        return ModelAPIError(
            f"模型接口网络错误:{type(exc).__name__}",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="server_error",
        )

    def _invalid_response(self, detail: str) -> ModelAPIError:
        """响应解析失败:重试无意义(同样的字节再要一遍还是坏),但值得换厂商试。"""
        return ModelAPIError(
            f"模型响应格式异常:{detail}",
            provider=self.provider.name,
            model=self.profile.model,
            error_type="invalid_response",
        )


# ------------------------------------------------------------------ 转换工具


def _to_openai_message(message: Message, *, replay_thinking: bool = False) -> dict[str, Any]:
    """统一 Message → OpenAI 消息。

    思考内容默认不出站(T3-9):主流端点不接受入站 reasoning,且思考原文对后续轮几乎
    没有增量信息。`replay_thinking=True` 是给自建端点(需要思考透传的 vLLM 一类)留的
    逃生口,字段名取 `REASONING_CONTENT_KEYS[0]`——与**入站**解析用同一张键名表,省得
    出站 / 入站两边各写一套容易对不上。
    """
    payload: dict[str, Any] = {"role": message.role}
    if isinstance(message.content, str):
        payload["content"] = message.content
    else:
        payload["content"] = [_to_openai_part(part) for part in message.content]
    if message.role == "tool" and message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    if message.thinking and replay_thinking:
        payload[REASONING_CONTENT_KEYS[0]] = message.thinking
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": call.arguments},
            }
            for call in message.tool_calls
        ]
        if isinstance(message.content, str) and not message.content:
            payload["content"] = None
    return payload


def _to_openai_part(part: TextPart | ImagePart) -> dict[str, Any]:
    """图像 Part → image_url:有 url 直传(厂商侧拉取),base64 数据拼 data URL(v1 仅图像)。"""
    if isinstance(part, TextPart):
        return {"type": "text", "text": part.text}
    url = part.url if part.url is not None else f"data:{part.media_type};base64,{part.data}"
    return {"type": "image_url", "image_url": {"url": url}}


def _flatten_content(content: Any) -> str:
    """兼容 content 为 str / 文本 Part 数组 / None 三种形态。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                chunks.append(item["text"])
        return "".join(chunks)
    return ""


def _extract_reasoning(message: dict[str, Any]) -> str | None:
    """按 REASONING_CONTENT_KEYS 顺序取第一个非空字段(键序即厂商命名优先级)。"""
    for key in REASONING_CONTENT_KEYS:
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _parse_usage(raw: Any) -> Usage:
    """usage 原始 dict → Usage;缺字段按 0,reasoning_tokens 取 completion 细节位。"""
    if not isinstance(raw, dict):
        return Usage()
    completion_details = raw.get("completion_tokens_details")
    # 口径归一(T3-8):prompt_tokens 含命中缓存的部分,交由 from_prompt_total 折减
    return Usage.from_prompt_total(
        prompt_tokens=int(raw.get("prompt_tokens") or 0),
        output_tokens=int(raw.get("completion_tokens") or 0),
        cache_read_tokens=_cache_read_tokens(raw),
        reasoning_tokens=int(
            completion_details.get("reasoning_tokens") or 0
            if isinstance(completion_details, dict)
            else 0
        ),
    )


def _cache_read_tokens(raw: dict[str, Any]) -> int:
    """取缓存命中数:同一厂家联盟里三种放法都要认(T3-8)。

    - `prompt_tokens_details.cached_tokens` —— OpenAI / DashScope 等标准位置;
    - `usage.cached_tokens` —— Moonshot 等把命中数放顶层的兼容端点;
    - `prompt_cache_hit_tokens` —— DeepSeek 自有键名(与 `prompt_cache_miss_tokens` 成对)。

    先查嵌套再查顶层:标准位置有值就以它为准,避免同一响应两种键并存时取错。
    """
    details = raw.get("prompt_tokens_details")
    for source in ((details if isinstance(details, dict) else {}), raw):
        for key in CACHE_READ_KEYS:
            value = source.get(key)
            if isinstance(value, int) and value > 0:
                return value
            if isinstance(value, str) and value.isdigit() and int(value) > 0:
                return int(value)
    return 0


def _map_finish_reason(raw: Any, has_tool_calls: bool) -> Any:
    """finish_reason → §2.1 模型级词表;白名单外的值(空 / 非标准)按 has_tool_calls
    兜底(有调用按 tool_calls,否则 stop):部分兼容端点不回该字段,不能因此丢终态。"""
    if isinstance(raw, str) and raw in _KNOWN_FINISH_REASONS:
        return raw
    return "tool_calls" if has_tool_calls else "stop"


def _safe_error_body(body: bytes, limit: int = 400) -> str:
    """截断错误响应体:只留可定位信息,绝不回显请求头 / 密钥。"""
    text = body.decode("utf-8", errors="replace").strip()
    return text[:limit] if text else "(空响应体)"
