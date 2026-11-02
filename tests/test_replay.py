"""T2-8:录制回放(黄金样本)与 TestModel 断言辅助。

黄金样本 `tests/fixtures/ollama/qwen3-14b/quickstart.json` 由 `scripts/record_fixture.py`
用本机 Ollama 录制(零 API 成本):prompt / instructions / temperature 与每次模型调用的
请求指纹 + 响应全文,外加那次 run 的事件序列与总用量。

回放侧照着 fixture 的声明重建同构 agent,断言事件序列、用量、终态与回答逐项一致——
「回放过了」因此等价于「模型看到的东西与录制时一模一样」,而不是碰巧还能跑。
注意:改了 provider 的消息组装 / 工具 schema 拼装,这里会红——那就重录,别改断言。
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from mainspring.agent import Agent
from mainspring.errors import AgentRunError
from mainspring.model import ModelSettings, StreamAggregator, TestModel
from mainspring.runner import RunConfig, Runner
from mainspring.testing import (
    NetworkBlocked,
    RecordingFixture,
    RecordingModel,
    ReplayModel,
    block_network,
    fixture_path,
    load_fixture,
    new_fixture,
    request_digest,
    save_fixture,
)
from mainspring.tool import tool
from mainspring.types import Message, ModelResponse, RunEvent, Usage

FIXTURES = Path(__file__).parent / "fixtures"
OLLAMA_CASE = FIXTURES / "ollama" / "qwen3-14b" / "quickstart.json"


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [event.type for event in self.events]


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


@tool
def word_count(text: str) -> int:
    """统计文本字符数。"""
    return len(text)


def _agent(fixture: RecordingFixture, model: ReplayModel) -> Agent:
    """按 fixture 快照的声明重建 agent:instructions / temperature 都取录制时的值。"""
    expected = fixture.expected
    assert expected is not None
    return Agent(
        name="mainspring",
        instructions=expected.instructions,
        model=model,
        model_settings=ModelSettings(temperature=expected.temperature),
        tools=[add, word_count],
    )


def _run(fixture: RecordingFixture, model: ReplayModel) -> tuple[Usage, str | None, str | None]:
    sink = ListSink()
    runner = Runner(sink=sink)
    result = runner.run_sync(_agent(fixture, model), fixture.expected.prompt or "", cfg=RunConfig())
    text = result.message.text_content() if result.message is not None else None
    return result.usage, result.finish_reason, text


def test_recorded_fixture_is_complete() -> None:
    fixture = load_fixture(OLLAMA_CASE)

    # v2(T3-10):请求指纹加了 tools_digest——只比工具名字的话,
    # 「顺手润色工具描述」这种改动回放照样全绿
    assert fixture.schema_version == 2
    assert (fixture.provider, fixture.model, fixture.case) == ("ollama", "qwen3:14b", "quickstart")
    assert fixture.recorded_at  # 录制时间可追溯
    expected = fixture.expected
    assert expected is not None and expected.prompt
    assert expected.instructions  # 黄金样本自带声明,不依赖当前 yaml
    assert "llm_call" in expected.event_types and "tool_call" in expected.event_types
    assert expected.total_usage.input_tokens > 0  # 真实用量,不是零值占位
    # 第一次交互模型自己决定调工具:样本里必须有 tool_calls,否则不叫「真实响应」
    assert fixture.interactions[0].response.message.tool_calls
    assert fixture.interactions[0].request.tool_names == ["add", "word_count"]


def test_replay_reproduces_recorded_run() -> None:
    """回放断言:事件序列、用量、终态、回答与录制一致。"""
    fixture = load_fixture(OLLAMA_CASE)
    model = ReplayModel(fixture)
    sink = ListSink()

    result = Runner(sink=sink).run_sync(
        _agent(fixture, model), fixture.expected.prompt or "", cfg=RunConfig()
    )

    assert fixture.expected is not None
    assert sink.types() == fixture.expected.event_types
    assert result.usage == fixture.expected.total_usage
    assert result.finish_reason == fixture.expected.finish_reason
    assert result.message is not None
    assert result.message.text_content() == fixture.expected.message_text
    # 回放用掉的交互数必须与录制一致:多一次少一次都说明路径变了
    assert len(model.requests) == len(fixture.interactions)


def test_replay_runs_inside_network_block() -> None:
    """主用例本身就在禁网下跑;这里再显式包一层,把「无需网络」写成断言。"""
    fixture = load_fixture(OLLAMA_CASE)
    with block_network():
        usage, finish_reason, text = _run(fixture, ReplayModel(fixture))

    assert usage == fixture.expected.total_usage
    assert finish_reason == "stop" and text


def test_ci_has_no_network_access() -> None:
    """autouse 的禁网 fixture 真的生效(否则上面几条「无网络」只是口号)。"""
    with pytest.raises(NetworkBlocked):
        socket.create_connection(("example.com", 80), timeout=0.1)


def test_network_block_allows_loopback_only() -> None:
    """回环必须放行:Windows 事件循环的 socketpair 就走 127.0.0.1,一刀切会连自己都禁掉。"""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]
    try:
        with block_network():
            assert socket.getaddrinfo(None, 0)  # 无主机名(本地)解析:放行
            assert socket.getaddrinfo("localhost", 0)  # 具名回环:放行
            # create_connection 放行(回环)
            socket.create_connection(("127.0.0.1", port), timeout=1.0).close()
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                # 放行的判定标准是「没被禁网拦住」,连通与否取决于监听队列,与本用例无关
                assert isinstance(probe.connect_ex(("127.0.0.1", port)), int)
            finally:
                probe.close()
            with pytest.raises(NetworkBlocked):
                socket.getaddrinfo("api.openai.com", 443)
            with pytest.raises(NetworkBlocked):
                socket.socket(socket.AF_INET, socket.SOCK_STREAM).connect(("10.0.0.1", 80))
    finally:
        listener.close()


def test_replay_detects_prompt_drift() -> None:
    """严格模式下请求指纹(含 prompt)不匹配即报漂移:黄金样本不是模糊参考,
    回放请求必须与录制逐字节对齐,否则「回放通过」就退化成「碰巧能跑」。
    """
    fixture = load_fixture(OLLAMA_CASE)
    model = ReplayModel(fixture)
    agent = _agent(fixture, model)

    with pytest.raises(AgentRunError, match="回放请求漂移"):
        Runner(sink=ListSink()).run_sync(agent, "换一个完全不同的说法", cfg=RunConfig())


def test_replay_non_strict_tolerates_drift() -> None:
    """非严格模式按顺序消费交互、不做指纹比对:用于「形状一致、内容允许漂移」
    的近似回放,以及刻意构造的漂移输入(见 test_replay_detects_prompt_drift)。
    """
    fixture = load_fixture(OLLAMA_CASE)
    model = ReplayModel(fixture, strict=False)

    usage, finish_reason, _text = _run(fixture, model)

    assert usage == fixture.expected.total_usage
    assert finish_reason == "stop"


def test_replay_exhausted_raises() -> None:
    """脚本条目耗尽仍来请求必须报错:静默返回会让测试假绿,断言撞上空值才炸。"""
    fixture = new_fixture(provider="test", model="test-model", case="empty")
    agent = Agent(name="demo", instructions="", model=ReplayModel(fixture), tools=[add])

    with pytest.raises(AgentRunError, match="回放脚本已耗尽"):
        Runner(sink=ListSink()).run_sync(agent, "随便问问")


async def _aggregate(model: ReplayModel, text: str) -> ModelResponse:
    aggregator = StreamAggregator()
    async for event in model.stream([Message(role="user", content=text)], [], ModelSettings()):
        aggregator.feed(event)
    return aggregator.result()


async def test_replay_stream_aggregates_to_recorded_response() -> None:
    fixture = load_fixture(OLLAMA_CASE)
    # 只验「分片合成一条完整响应」,不做请求比对(这里刻意不传工具)
    model = ReplayModel(fixture, strict=False)

    first = await _aggregate(model, fixture.expected.prompt or "")
    second = await _aggregate(model, "工具结果回填后继续")

    assert first == fixture.interactions[0].response  # 工具调用型响应
    assert first.message.tool_calls  # 分片 → tool_call delta → 聚合回 tool_calls
    assert second == fixture.interactions[1].response  # 文本型响应(分片拼回原文)
    assert second.message.text_content() == fixture.expected.message_text


async def test_recording_model_wraps_and_records() -> None:
    inner = TestModel(["录下来的回答"])
    fixture = new_fixture(provider="test", model="test-model", case="wrap")
    recorder = RecordingModel(inner, fixture)
    messages = [Message(role="user", content="你好")]

    response = await recorder.chat(messages, [], ModelSettings())

    assert response.message.text_content() == "录下来的回答"
    assert len(fixture.interactions) == 1
    assert fixture.interactions[0].request == request_digest(messages, [])
    # 录下来的东西能被原样回放
    replayed = await ReplayModel(fixture).chat(messages, [], ModelSettings())
    assert replayed == response


async def test_recording_model_records_streamed_response() -> None:
    """流式响应要被聚合落盘:回放侧拿到的是完整响应而非分片,
    否则录制与回放走的就是两套数据形状。
    """
    inner = TestModel(["流式回答"])
    fixture = new_fixture(provider="test", model="test-model", case="stream")
    recorder = RecordingModel(inner, fixture)

    chunks = [
        event.text
        async for event in recorder.stream(
            [Message(role="user", content="你好")], [], ModelSettings()
        )
        if event.type == "text"
    ]

    assert "".join(chunk for chunk in chunks if chunk) == "流式回答"
    assert fixture.interactions[0].response.message.text_content() == "流式回答"


def test_fixture_roundtrip_and_version_guard(tmp_path: Path) -> None:
    """两件事:序列化往返无损;schema_version 不认识就拒载。

    版本闸门挡住的是「旧样本被新代码按新结构误读」——宁可显式报错,
    也不能让字段错位悄悄变成错误的断言。
    """
    fixture = new_fixture(provider="ollama", model="qwen3:14b", case="roundtrip")
    path = fixture_path(tmp_path, fixture.provider, fixture.model, fixture.case)

    save_fixture(fixture, path)
    restored = load_fixture(path)

    assert restored == fixture
    assert path == tmp_path / "ollama" / "qwen3-14b" / "roundtrip.json"

    saved = path.read_text(encoding="utf-8")
    path.write_text(saved.replace('"schema_version": 2', '"schema_version": 99'), encoding="utf-8")
    with pytest.raises(AgentRunError, match="版本"):
        load_fixture(path)


async def test_testmodel_assert_helpers() -> None:
    model = TestModel(["第一条"])
    model.add("第二条")

    assert model.remaining == 2
    assert model.call_count == 0
    with pytest.raises(AgentRunError, match="尚未被调用"):
        _ = model.last_call

    await model.chat([Message(role="user", content="问")], [], ModelSettings())
    await model.chat([Message(role="user", content="再问")], [], ModelSettings())

    assert model.call_count == 2 and model.remaining == 0
    assert model.last_call.messages[-1].text_content() == "再问"  # 模型最后看到的输入
    model.assert_exhausted()  # 全部用完才安静

    model.add("多出来的一条")
    with pytest.raises(AssertionError, match="还剩 1 条脚本未使用"):
        model.assert_exhausted()
