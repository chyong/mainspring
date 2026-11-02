"""T3-5:流式完善——断流单次重试 / usage 与 finish 帧下传 / 取消传播与 cancelled 终态。

三条验收线各一组用例:

① **断流重试只在单次调用内发生**:首帧前失败重来一次(封顶 2 次),已推出的内容不重来
   (半个答案接半个答案比失败更糟),不跨步重试(那是 Runner 的循环语义);
② **流式事件补齐**:usage / finish 帧也下传成 llm_delta,客户端不必等 run_finished
   才知道这轮花了多少、为什么结束;
③ **取消是正常终态**:在途工具任务一并取消(不留后台孤儿)、快照落 status=cancelled、
   run_finished 带 cancelled —— 最后取消本身照旧向上抛,不吞。

夹具用 httpx.MockTransport + 自定义 AsyncByteStream 造「推到一半断线」,全程不碰网络。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from mainspring.agent import Agent
from mainspring.errors import ModelAPIError
from mainspring.model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamAggregator,
    TestModel,
    stream_single_retry,
)
from mainspring.providers._openai_compat import OpenAICompatibleModel
from mainspring.providers.anthropic import AnthropicModel
from mainspring.providers.gemini import GeminiModel
from mainspring.runner import RunConfig, Runner
from mainspring.session import MemoryCheckpoint, MemoryStore
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, ToolSpec, Usage
from pydantic import SecretStr

BASE_URL = "https://api.example.com/v1"
Handler = "Callable[[httpx.Request], httpx.Response]"


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, event_type: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == event_type]

    @property
    def run_id(self) -> str:
        return self.events[0].run_id


class _BrokenStream(httpx.AsyncByteStream):
    """先吐若干字节再抛异常:模拟 SSE 推送到一半连接断掉。"""

    def __init__(self, chunks: list[bytes], exc: Exception) -> None:
        self._chunks = chunks
        self._exc = exc

    async def __aiter__(self) -> AsyncIterator[bytes]:  # noqa: F821 - 见文件头说明
        for chunk in self._chunks:
            yield chunk
        raise self._exc


def _text_frame(text: str) -> bytes:
    payload = json.dumps(
        {"choices": [{"delta": {"content": text}, "finish_reason": None}], "usage": None},
        ensure_ascii=False,
    )
    return f"data: {payload}\n\n".encode()


def _tail_frames() -> list[bytes]:
    """收尾两帧:带 usage 的空 choices 帧 + finish 帧(§2.1 SSE 边界)。"""
    usage = 'data: {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}\n\n'
    finish = 'data: {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": null}\n\n'
    done = "data: [DONE]\n\n"
    return [usage.encode(), finish.encode(), done.encode()]


def _ok_stream(text: str = "好了") -> httpx.Response:
    return httpx.Response(200, content=b"".join([_text_frame(text), *_tail_frames()]))


def _model(handler: object) -> OpenAICompatibleModel:
    return OpenAICompatibleModel(
        profile=ModelProfile(model="test-model", context_window=8192, supports_tools=True),
        provider=Provider(name="openai", base_url=BASE_URL, api_key=SecretStr("sk-test")),
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )


async def _collect_any(model: ChatModel, tools: list[ToolSpec] | None = None):
    """把任意方言的流式输出聚合成一条完整响应(三家方言共用)。"""
    aggregator = StreamAggregator()
    async for event in model.stream(
        [Message(role="user", content="hi")], tools or [], ModelSettings()
    ):
        aggregator.feed(event)
    return aggregator.result()


async def _collect(model: OpenAICompatibleModel, tools: list[ToolSpec] | None = None):
    return await _collect_any(model, tools)


# ---------------------------------------------------------------- 断流重试


async def test_break_before_first_token_retries_once_and_reports_attempts() -> None:
    """首帧前断线:整次调用重来一次,attempts 如实上报(重试成本不许藏)。"""
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1:
            return httpx.Response(200, stream=_BrokenStream([], httpx.ReadError("reset")))
        return _ok_stream()

    response = await _collect(_model(handler))

    assert len(seen) == 2  # 首次 + 一次重试
    assert response.message.text_content() == "好了"
    assert response.attempts == 2


async def test_break_after_content_is_not_retried() -> None:
    """已推出内容就撤不回来:重来只会让调用方看到两段拼接的答案。"""
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        return httpx.Response(
            200, stream=_BrokenStream([_text_frame("半句")], httpx.ReadError("reset"))
        )

    with pytest.raises(ModelAPIError) as excinfo:
        await _collect(_model(handler))

    assert len(seen) == 1  # 一次都不重来
    assert excinfo.value.error_type == "server_error"


async def test_auth_error_is_not_retried_even_before_first_token() -> None:
    """可重试性看错误分类,不看「推没推出去」:401 再来一次还是 401。"""
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        return httpx.Response(401, json={"error": {"message": "bad key"}})

    with pytest.raises(ModelAPIError) as excinfo:
        await _collect(_model(handler))

    assert len(seen) == 1
    assert excinfo.value.error_type == "auth_error"


async def test_retry_stops_at_two_attempts() -> None:
    """封顶两次:断流反复发生也不无限重来。"""
    seen: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        return httpx.Response(200, stream=_BrokenStream([], httpx.ReadError("reset")))

    with pytest.raises(ModelAPIError):
        await _collect(_model(handler))

    assert len(seen) == 2


async def test_normal_stream_reports_single_attempt_and_usage() -> None:
    """基线:正常流恰好一次尝试;usage 帧数值原样透传、finish 帧决定 finish_reason。"""
    response = await _collect(_model(lambda request: _ok_stream()))

    assert response.attempts == 1
    assert response.usage.input_tokens == 7 and response.usage.output_tokens == 3
    assert response.finish_reason == "stop"


async def test_retry_helper_passes_non_model_errors_through() -> None:
    """只兜模型层错误:其它异常原样上抛,不被包成「重试了一次」。"""

    async def broken():
        raise ValueError("不是模型错误")
        yield  # pragma: no cover - 让函数成为异步生成器

    with pytest.raises(ValueError, match="不是模型错误"):
        async for _ in stream_single_retry(broken):
            pass  # pragma: no cover


async def test_anthropic_and_gemini_share_the_same_retry_wrapper() -> None:
    """三家方言都走同一条重试策略:漏接一家只会在真机上现形,所以用夹具钉住。"""
    gemini_seen: list[int] = []

    def gemini_handler(request: httpx.Request) -> httpx.Response:
        gemini_seen.append(1)
        if len(gemini_seen) == 1:
            return httpx.Response(200, stream=_BrokenStream([], httpx.ReadError("reset")))
        body = {"candidates": [{"content": {"parts": [{"text": "好了"}]}, "finishReason": "STOP"}]}
        return httpx.Response(200, content=f"data: {json.dumps(body)}\n\n".encode())

    gemini = GeminiModel(
        profile=ModelProfile(model="gemini-test", context_window=1000, supports_tools=True),
        provider=Provider(name="gemini", base_url=BASE_URL, api_key=SecretStr("goog-test")),
        transport=httpx.MockTransport(gemini_handler),
    )
    gemini_result = await _collect_any(gemini)
    assert len(gemini_seen) == 2 and gemini_result.attempts == 2

    anthropic_seen: list[int] = []

    def anthropic_handler(request: httpx.Request) -> httpx.Response:
        anthropic_seen.append(1)
        if len(anthropic_seen) == 1:
            return httpx.Response(200, stream=_BrokenStream([], httpx.ReadError("reset")))
        frames = [
            ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 5}}}),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "好了"},
                },
            ),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 3},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        lines = [f"event: {name}\ndata: {json.dumps(data)}\n" for name, data in frames]
        return httpx.Response(200, content="\n".join(lines).encode())

    anthropic = AnthropicModel(
        profile=ModelProfile(model="claude-test", context_window=1000, supports_tools=True),
        provider=Provider(name="anthropic", base_url=BASE_URL, api_key=SecretStr("sk-ant-test")),
        transport=httpx.MockTransport(anthropic_handler),
    )
    anthropic_result = await _collect_any(anthropic)
    assert len(anthropic_seen) == 2 and anthropic_result.attempts == 2
    assert anthropic_result.message.text_content() == "好了"


# ---------------------------------------------------------------- 事件下传


async def test_runner_forwards_usage_and_finish_deltas() -> None:
    """usage / finish 帧也是 llm_delta:客户端要能就地显示「花了多少、为什么结束」。"""
    sink = ListSink()
    model = TestModel([_reply("好了")])
    agent = Agent(name="stream", instructions="", model=model)

    events = [event async for event in Runner(sink=sink).stream(agent, "hi")]

    deltas = [event.payload["delta"] for event in events if event.type == "llm_delta"]
    kinds = [delta["type"] for delta in deltas]
    assert "text" in kinds and "usage" in kinds and "finish" in kinds
    assert deltas[-1]["finish_reason"] == "stop"
    # llm_call 的 attempts 仍来自聚合结果(流式默认 1 次,断流重试后才 >1)
    assert sink.of_type("llm_call")[-1].payload["attempts"] == 1


# ---------------------------------------------------------------- 取消传播


def _reply(text: str) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content=text), usage=Usage(), finish_reason="stop"
    )


def _tool_reply(call: ToolCall) -> ModelResponse:
    return ModelResponse(
        message=Message(role="assistant", content="", tool_calls=[call]),
        usage=Usage(),
        finish_reason="tool_calls",
    )


async def test_cancel_cancels_inflight_tool_and_lands_cancelled_state() -> None:
    """取消传播:在途工具任务随 run 一起收尾,快照落 cancelled,终态事件照发。"""
    started = asyncio.Event()
    stopped = asyncio.Event()

    @tool
    async def slow() -> str:
        """慢工具:用来观察取消是否传到在途任务。"""
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()
        return "never"

    checkpoint = MemoryCheckpoint()
    sink = ListSink()
    runner = Runner(checkpoint=checkpoint, sink=sink)
    model = TestModel([_tool_reply(ToolCall(id="c1", name="slow", arguments="{}"))])
    agent = Agent(name="cancel", instructions="", model=model, tools=[slow])

    # 带墙钟预算:工具在独立 task 里跑,取消必须显式收尾(否则任务泄漏)
    task = asyncio.create_task(
        runner.run(agent, "go", cfg=RunConfig(wall_clock=timedelta(seconds=60)))
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.is_set()  # 工具任务被取消收尾,不是留在后台继续跑
    finished = sink.of_type("run_finished")
    assert finished and finished[-1].payload["finish_reason"] == "cancelled"
    assert sink.of_type("run_failed") == []  # 取消不是异常,不走 run_failed
    snapshot = await checkpoint.load_run(sink.run_id)
    assert snapshot is not None and snapshot.status == "cancelled"


async def test_cancel_before_state_ready_skips_terminal_event() -> None:
    """连执行态都没建好就取消:没有 run_finished 可发,但取消照样抛回去。"""

    class _SlowStore(MemoryStore):
        async def load(self, session_id: str) -> list[Message]:
            await asyncio.sleep(30)
            return []

    sink = ListSink()
    runner = Runner(store=_SlowStore(), sink=sink)
    agent = Agent(name="slow-load", instructions="", model=TestModel(["hi"]))

    task = asyncio.create_task(runner.run(agent, "go", session=runner.session("s1")))
    await asyncio.sleep(0.01)  # 让 run 走到 session.load
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sink.of_type("run_finished") == []


async def test_shutdown_finishes_active_run_as_cancelled() -> None:
    """优雅停机(§2.6):置 cancelled 后 run 在步首收口,而不是硬杀。"""
    started = asyncio.Event()
    release = asyncio.Event()

    @tool
    async def wait_tool() -> str:
        """等一个外部信号。"""
        started.set()
        await release.wait()
        return "ok"

    sink = ListSink()
    runner = Runner(sink=sink)
    model = TestModel(
        [
            _tool_reply(ToolCall(id="c1", name="wait_tool", arguments="{}")),
            _reply("不该跑到这里"),
        ]
    )
    agent = Agent(name="graceful", instructions="", model=model, tools=[wait_tool])

    task = asyncio.create_task(runner.run(agent, "go"))
    await asyncio.wait_for(started.wait(), timeout=5)
    assert await runner.shutdown() == 1  # 一个 in-flight run 落了最后一次快照

    release.set()
    result = await task

    assert result.finish_reason == "cancelled"
    assert sink.of_type("run_finished")[-1].payload["finish_reason"] == "cancelled"
    assert model.remaining == 1  # 收口在那一步之前:第二步的模型调用没发生
