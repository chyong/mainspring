"""录一组编码 Agent 的确定性回放素材(T10-7,零 API 成本 / CI 禁网可复现)。

运行:
    uv run --no-sync python scripts/record_coding_agent_fixture.py

产物:`tests/fixtures/coding_tools/coding_agent_replay.json`。与 `scripts/record_fixture.py`
(本机 Ollama 录真实响应)不同,这里底座是 **TestModel 脚本**:录制的是「装配件把什么
送进模型」这条契约,不是某个厂商的语气。因此脚本完全确定、不需要 key、不需要网络,
重录产物逐字节稳定(recorded_at 除外)。

为什么还要 strict 回放:core 的请求指纹同时覆盖 messages(含 system 常量区里的 persona
全文)与 tools(名字 + 描述 + 参数 schema)。提示词改一个标点、工具描述顺手润色一句、
工具集增删或换序,回放都会当场红——这正是「提示词是产品资产,改动须过回放用例」
的可执行版本。改完 persona 或工具描述后,依次做:

    1. 升 mainspring_coding_tools/persona.py 的 PERSONA_VERSION(仅提示词改动时);
    2. 更新 tests/fixtures/coding_tools/persona.txt 全文快照;
    3. 重跑本脚本;
    4. 跑 pytest tests/test_coding_agent.py。

不要为了「让回放变绿」去放宽 strict,那等于把锁拆了。
"""

from __future__ import annotations

import sys
from pathlib import Path

from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.testing import ExpectedRun, RecordingModel, new_fixture, save_fixture
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import (
    SafetyPolicy,
    TodoBoard,
    build_coding_agent,
    build_coding_tools,
    default_run_config,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "coding_tools" / "coding_agent_replay.json"

# 固定 prompt:回放侧从 fixture.expected.prompt 读取,不另写一份字面量(防手写漂移)。
PROMPT = "列出当前会话的任务清单,然后用一句话说明下一步。"
TOOL_CALL_ID = "c1"


class Collector:
    """安静收集事件(录制期间不刷屏),等价于测试里的 ListSink。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)


def scripted_model() -> TestModel:
    """确定性两步脚本:先选 todo_list 读清单,再给终答。

    特意只用 todo_list:它的结果只取决于空的 TodoBoard(``(清单为空)``),不含
    项目根路径、不含真实文件内容,因此 messages_digest 不随仓库文件增减而漂移。
    工具集本身(九件套的名字 / 描述 / schema)仍整份进 tools_digest,一样锁得住。
    """
    return TestModel(
        [
            ModelResponse(
                message=Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(id=TOOL_CALL_ID, name="todo_list", arguments="{}")],
                ),
                usage=Usage(),
                finish_reason="tool_calls",
            ),
            "清单为空,下一步先用 glob / read_file 看清代码。",
        ]
    )


def main() -> int:
    """录一次编码 Agent run 并落盘夹具;返回 0。

    policy / tools / agent / cfg 必须与 tests/test_coding_agent.py 的回放侧一致,
    否则第一次请求指纹就对不上——这是设计,不是 bug。
    """
    policy = SafetyPolicy(ROOT)
    tools = build_coding_tools(policy)
    fixture = new_fixture(provider="testmodel", model="scripted", case="coding-agent")
    base = scripted_model()
    recording = RecordingModel(base, fixture)
    agent = build_coding_agent(recording, tools, policy)

    sink = Collector()
    result = Runner(sink=sink).run_sync(agent, PROMPT, deps=TodoBoard(), cfg=default_run_config())
    base.assert_exhausted()  # 脚本没跑完就落盘会产出半截夹具,宁可报错

    fixture.expected = ExpectedRun(
        prompt=PROMPT,
        instructions=agent.instructions,  # type: ignore[arg-type]  # 工厂保证是 str
        temperature=None,
        event_types=[event.type for event in sink.events],
        total_usage=result.usage,
        finish_reason=result.finish_reason,
        message_text=result.message.text_content() if result.message is not None else None,
    )
    save_fixture(fixture, FIXTURE)

    print(f"fixture 已写入 {FIXTURE}")
    print(f"交互 {len(fixture.interactions)} 次,事件 {len(sink.events)} 条")
    print(f"工具清单 {[item.spec.name for item in tools]}")
    print(f"终态 {result.finish_reason}: {fixture.expected.message_text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
