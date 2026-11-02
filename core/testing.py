"""测试替身与录制回放(T2-8):CI 全程零外部 API 调用。

    RecordingFixture  一次录制的载体:provider / model / case + 逐次交互 + 黄金期望
    RecordingModel    包装任意 ChatModel,把真实 ModelResponse 逐次落 fixture
    ReplayModel       从 fixture 回放;strict 模式下请求摘要漂移即报错
    load_fixture / save_fixture / fixture_path   按 provider + 模型归档(JSON)
    block_network     CI 禁网上下文:任何 socket 连接当场失败

为什么要请求摘要:回放最容易假绿——prompt 悄悄变了、模型照旧返回旧响应,用例还过。
strict 模式把「第 N 次请求的消息摘要 / 工具清单」与录制时比对,让 prompt 漂移变成红。

与 TestModel 的分工:TestModel 手写脚本(不依赖任何真实响应),本模块录制真实响应。
CI 用前者写绝大多数用例,用后者锁住「真模型到底怎么回」的黄金样本。

夹具契约:interactions 按调用顺序逐次消耗,请求次数 / 顺序对不上当场报错;prompt 或工具
定义(名字、描述、参数 schema)有漂移,strict 回放立刻红——此时重录夹具,不要放宽 strict
来让测试闭嘴。
"""

from __future__ import annotations

import json
import socket
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest import mock

from pydantic import BaseModel

from .errors import AgentRunError
from .model import (
    ChatModel,
    ModelProfile,
    ModelSettings,
    Provider,
    StreamAggregator,
    StreamEvent,
    ToolCallDelta,
)
from .types import Message, ModelResponse, ToolSpec, Usage

__all__ = [
    "NetworkBlocked",
    "RecordedInteraction",
    "RecordingFixture",
    "RecordingModel",
    "ReplayModel",
    "RequestDigest",
    "block_network",
    "fixture_path",
    "load_fixture",
    "new_fixture",
    "request_digest",
    "save_fixture",
]

# 夹具结构版本:指纹口径 / 字段语义变更时 +1,load_fixture 据此拒绝旧版夹具
FIXTURE_SCHEMA_VERSION = 2


class NetworkBlocked(RuntimeError):
    """CI 禁网命中:测试期间任何 socket 连接都说明有用例偷偷走了网络。"""


class RequestDigest(BaseModel):
    """请求指纹:消息内容摘要 + 工具清单 + 工具 schema 摘要,用于检测提示漂移。

    2026-10-30 T3-10 补 `tools_digest` 并把 schema 版本升到 2:原来只比工具**名字**,
    于是「有人顺手润色了工具 docstring」这种最典型的改动,回放照样全绿——模型看到的
    工具描述变了,行为很可能就变了,而核对清单里根本看不出这件事。名字 + 描述 + 参数
    schema 一起取指纹,改一个字就红。
    """

    messages_digest: str
    message_count: int
    tool_names: list[str] = []
    tools_digest: str = ""  # 工具描述 + 参数 schema 的指纹;空值只出现在 schema v1 老夹具里


class RecordedInteraction(BaseModel):
    """一次模型调用的录制:请求指纹 + 响应全文;list 中的先后顺序即回放顺序。"""

    request: RequestDigest
    response: ModelResponse


class ExpectedRun(BaseModel):
    """黄金期望:录制那次 run 的输入与结果,回放后逐项比对。

    instructions / temperature 一并快照下来:回放侧照录制时的声明重建 agent,而不是现读
    yaml——yaml 是给人改的,黄金样本要能长期稳定地证明「模型看到的东西没变」。
    """

    prompt: str | None = None  # 录制时的用户输入:回放侧照它重跑,保证请求可比
    instructions: str = ""
    temperature: float | None = None
    event_types: list[str] = []
    total_usage: Usage = Usage()
    finish_reason: str | None = None
    message_text: str | None = None


class RecordingFixture(BaseModel):
    """一次录制的完整载体(按 provider + 模型归档为 JSON)。

    interactions 按调用顺序追加,ReplayModel 依同序回放;expected 可为 None——只回放
    逐次交互、不做整 run 黄金比对的场景。
    """

    schema_version: int = FIXTURE_SCHEMA_VERSION
    provider: str
    model: str
    case: str
    recorded_at: str
    interactions: list[RecordedInteraction] = []
    expected: ExpectedRun | None = None


def request_digest(messages: list[Message], tools: list[ToolSpec]) -> RequestDigest:
    """请求指纹:role / 内容 / 工具调用拼串后取 sha256(前 16 位足够比对)。

    消息间、role / 正文 / 工具调用字段间各用控制字符分隔,不同消息不会拼出同串;工具侧
    对 name + description + 参数 schema 的完整 JSON 取指纹(为何必须带描述,见
    RequestDigest 的 T3-10 记录)。
    """
    parts: list[str] = []
    for message in messages:
        calls = "|".join(f"{call.name}:{call.arguments}" for call in message.tool_calls)
        parts.append(f"{message.role}\x1f{message.text_content()}\x1f{calls}")
    digest = sha256("\x1e".join(parts).encode("utf-8")).hexdigest()[:16]
    tools_blob = json.dumps(
        [spec.model_dump(mode="json") for spec in tools], sort_keys=True, ensure_ascii=False
    )
    return RequestDigest(
        messages_digest=digest,
        message_count=len(messages),
        tool_names=[spec.name for spec in tools],
        tools_digest=sha256(tools_blob.encode("utf-8")).hexdigest()[:16],
    )


def fixture_path(root: Path, provider: str, model: str, case: str) -> Path:
    """按 provider + 模型归档:`{root}/{provider}/{model}/{case}.json`。

    模型名里的 `:` / `/` 换成 `-`(文件名安全),保证 Windows / Linux 同一套路径。
    """
    safe_model = model.replace(":", "-").replace("/", "-")
    return root / provider / safe_model / f"{case}.json"


def save_fixture(fixture: RecordingFixture, path: Path) -> None:
    """写 fixture(UTF-8 + 缩进 2,便于 review 差异);父目录自动创建。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(fixture.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_fixture(path: Path) -> RecordingFixture:
    """读 fixture;版本不符直接报错,避免旧夹具悄悄失效。"""
    fixture = RecordingFixture.model_validate_json(path.read_text(encoding="utf-8"))
    if fixture.schema_version != FIXTURE_SCHEMA_VERSION:
        raise AgentRunError(
            f"fixture {path} 版本为 {fixture.schema_version},当前支持 {FIXTURE_SCHEMA_VERSION}"
        )
    return fixture


class RecordingModel(ChatModel):
    """包装真实模型:转发调用,把每次响应记进 fixture(不改响应本身)。

    只录 chat 的最终响应,不录流式分片——回放侧由响应合成同一套 StreamEvent,
    夹具因此小而稳定;真要看分片形态,那是 provider 层用例的事。
    """

    def __init__(self, inner: ChatModel, fixture: RecordingFixture) -> None:
        super().__init__(profile=inner.profile, provider=inner.provider, settings=inner.settings)
        self.inner = inner
        self.fixture = fixture

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """先转发后录制:转发抛错则不落夹具,夹具里只有真实发生过的调用。"""
        response = await self.inner.chat(messages, tools, settings)
        self.record(request_digest(messages, tools), response)
        return response

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """流式:分片原样转发,结束后把聚合出的最终响应落一条录制(与 chat 同构)。"""
        aggregator = StreamAggregator()
        async for event in self.inner.stream(messages, tools, settings):
            aggregator.feed(event)
            yield event
        self.record(request_digest(messages, tools), aggregator.result())

    def record(self, request: RequestDigest, response: ModelResponse) -> None:
        """追加一条录制;按调用先后 append,回放侧依赖这一顺序。"""
        self.fixture.interactions.append(RecordedInteraction(request=request, response=response))


class ReplayModel(ChatModel):
    """从 fixture 回放(CI 零网络):按录制顺序逐次返回,耗尽即报错。

    strict=True(默认)时比对请求指纹:prompt / 工具清单漂移立刻红,而不是拿着旧响应
    假装通过;strict=False 供「只关心响应」的场景放宽。

    profile / provider 是按 fixture 合成的占位(能力全开),只满足 ChatModel 构造与
    Runner 的能力分派,不代表录制时真实模型的能力——依赖 profile 的分派若与录制时
    不一致,strict 指纹比对会当场暴露,而不是静默错回放。
    """

    __test__ = False  # pytest 按 Test* 前缀收集,本类仅命名相近

    def __init__(self, fixture: RecordingFixture, *, strict: bool = True) -> None:
        super().__init__(
            profile=ModelProfile(
                model=fixture.model,
                context_window=32768,
                supports_tools=True,
                supports_parallel_tool_calls=True,
                supports_json="json_schema",
                supports_reasoning=True,
            ),
            provider=Provider(name=fixture.provider),
        )
        self.fixture = fixture
        self.strict = strict
        self._cursor = 0
        self.requests: list[RequestDigest] = []  # 留痕本轮回放实际请求,供用例断言

    def _next(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """按序取下一次交互:耗尽报错;strict 下与录制指纹不符即报错。

        返回响应的深拷贝——调用方改动不会污染 fixture,同一夹具可在多个用例里复用。
        """
        digest = request_digest(messages, tools)
        self.requests.append(digest)
        if self._cursor >= len(self.fixture.interactions):
            raise AgentRunError(
                f"回放脚本已耗尽(fixture {self.fixture.case} 只有 "
                f"{len(self.fixture.interactions)} 次交互):真实模型会再调用一次"
            )
        recorded = self.fixture.interactions[self._cursor]
        self._cursor += 1
        if self.strict and recorded.request != digest:
            raise AgentRunError(
                f"回放请求漂移(fixture {self.fixture.case} 第 {self._cursor} 次调用):"
                f"录制时 {recorded.request.message_count} 条消息 / 工具 "
                f"{recorded.request.tool_names},本次 {digest.message_count} 条 / 工具 "
                f"{digest.tool_names}"
                + (
                    ";工具名字没变但描述 / 参数 schema 变了(这就是要红的原因)"
                    if recorded.request.tool_names == digest.tool_names
                    else ";请重录 fixture 或检查 prompt 变更"
                )
            )
        return recorded.response.model_copy(deep=True)

    async def chat(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> ModelResponse:
        """同步取下一次录制响应;settings 被忽略(回放不真正调用模型)。"""
        return self._next(messages, tools, settings)

    async def stream(
        self, messages: list[Message], tools: list[ToolSpec], settings: ModelSettings
    ) -> AsyncIterator[StreamEvent]:
        """流式回放:由录制响应合成分片流——分片形态是合成的,聚合结果与录制一致。"""
        response = self._next(messages, tools, settings)
        # 规范序(§2.1):thinking → text → tool_calls → usage → finish
        if response.message.thinking:
            yield StreamEvent(type="thinking", thinking=response.message.thinking)
        text = response.message.text_content()
        for index in range(0, len(text), 4):
            yield StreamEvent(type="text", text=text[index : index + 4])
        for position, call in enumerate(response.message.tool_calls):
            yield StreamEvent(
                type="tool_call",
                tool_call=ToolCallDelta(
                    index=position, id=call.id, name=call.name, arguments=call.arguments
                ),
            )
        yield StreamEvent(type="usage", usage=response.usage)
        yield StreamEvent(type="finish", finish_reason=response.finish_reason)


# 回环白名单(精确匹配);127.* 网段与 v4-mapped(::ffff:127.*)在 _ensure_local 另行放行
_LOOPBACK_HOSTS = frozenset({"localhost", "::1", "0.0.0.0", ""})


def _ensure_local(address: Any) -> None:
    """放行回环、拦截远端。回环必须放行:Windows 的 ProactorEventLoop 自管道走 socketpair,
    socketpair 的 fallback 实现就是连一次 127.0.0.1——一刀切禁网会把事件循环自己也禁掉。
    """
    host = address[0] if isinstance(address, tuple) and address else address
    if host is None:
        return
    text = host.decode() if isinstance(host, bytes) else str(host)
    if text in _LOOPBACK_HOSTS or text.startswith("127.") or text.startswith("::ffff:127."):
        return
    raise NetworkBlocked(
        f"CI 期间禁止访问外部网络({text}):请改用 TestModel / ReplayModel 或 mock 传输层"
    )


@contextmanager
def block_network() -> Iterator[None]:
    """禁网上下文:任何**外部**连接 / 域名解析一律失败(回环放行,见 _ensure_local)。

    覆盖出网四步:connect / connect_ex / create_connection / getaddrinfo。本机 Ollama
    这类零成本冒烟照旧可跑,云端 API 在 CI 里则无处可藏。
    """
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection
    original_getaddrinfo = socket.getaddrinfo

    def guarded_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_local(address)
        return original_connect(self, address, *args, **kwargs)

    def guarded_connect_ex(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_local(address)
        return original_connect_ex(self, address, *args, **kwargs)

    def guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_local(address)
        return original_create_connection(address, *args, **kwargs)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        _ensure_local(host)
        return original_getaddrinfo(host, *args, **kwargs)

    patches: list[Any] = [
        mock.patch.object(socket.socket, "connect", guarded_connect),
        mock.patch.object(socket.socket, "connect_ex", guarded_connect_ex),
        mock.patch.object(socket, "create_connection", guarded_create_connection),
        mock.patch.object(socket, "getaddrinfo", guarded_getaddrinfo),
    ]
    for patch in patches:
        patch.start()
    try:
        yield
    finally:
        for patch in reversed(patches):
            patch.stop()


def new_fixture(*, provider: str, model: str, case: str) -> RecordingFixture:
    """新建空夹具(录制入口;时间戳由本函数统一打,避免每次手写)。"""
    return RecordingFixture(
        provider=provider,
        model=model,
        case=case,
        recorded_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
