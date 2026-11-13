"""T10-7 编码 Agent 装配:persona 快照 / TestModel 工具选择 / strict 回放 / core 零触碰。

三道锁各管一件事:

1. ``persona.txt`` 全文逐字快照 + 版本号:提示词是产品资产,改一个标点也红;
2. TestModel 脚本驱动验收:模型确实按规范先读后记、system 常量区确实拿到 persona;
3. ``coding_agent_replay.json`` strict 回放:请求指纹含消息(含 persona)与工具
   名字 / 描述 / schema,**任何一侧漂移都红**——用例里主动注入两种漂移证明锁有效。

录制脚本 ``scripts/record_coding_agent_fixture.py`` 的底座是 TestModel(零 API / 零网络),
不是某个厂商的真实响应:本卡要冻结的是「装配件把什么送进模型」这条契约。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from mainspring.agent import Agent, StaticSkill
from mainspring.errors import AgentRunError
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring.testing import ReplayModel, load_fixture
from mainspring.types import Message, ModelResponse, RunEvent, ToolCall, Usage
from mainspring_coding_tools import (
    CODING_AGENT_NAME,
    CODING_PERSONA,
    DEFAULT_INSTRUCTIONS,
    DEFAULT_MAX_TURNS,
    DEFAULT_TOKEN_BUDGET,
    PERSONA_NAME,
    PERSONA_VERSION,
    SafetyHook,
    SafetyPolicy,
    SafetyTextGuardrail,
    TodoBindingHook,
    TodoBoard,
    build_coding_agent,
    build_coding_tools,
    default_run_config,
)

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = Path(__file__).parent / "fixtures" / "coding_tools"
REPLAY_FIXTURE = SNAPSHOTS / "coding_agent_replay.json"

EXPECTED_TOOLS = [
    "read_file",
    "write_file",
    "edit_file",
    "glob",
    "grep",
    "web_search",  # T15-⑥ web 工具包:出网通道(搜索 / 抓取)
    "web_fetch",
    "bash",
    "bash_bg",  # T15-⑨ 后台任务三件套:长构建 / dev server 不阻塞
    "job_status",
    "job_kill",
    "todo_add",
    "todo_update",
    "todo_list",
]


class ListSink:
    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)

    def of_type(self, name: str) -> list[RunEvent]:
        return [event for event in self.events if event.type == name]


def _calls(*specs: tuple[str, str, dict[str, Any]]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
                for call_id, name, args in specs
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _assembly(root: Path | None = None) -> tuple[SafetyPolicy, list[Any]]:
    policy = SafetyPolicy(root or ROOT)
    return policy, build_coding_tools(policy)


def test_persona_snapshot_locks_full_text_and_version() -> None:
    """全文逐字比对 + 标题里的版本号必须等于常量(升版本必须同步改文本)。"""
    snapshot = (SNAPSHOTS / "persona.txt").read_text(encoding="utf-8")
    assert snapshot == CODING_PERSONA, "提示词漂移:更新快照并重录回放夹具"
    assert PERSONA_VERSION == "2"
    assert snapshot.splitlines()[0] == f"# 编码智能体工作规范 v{PERSONA_VERSION}"
    rules = ("先读后改", "edit_file", "unified_diff", "todo_add", "人工审批", "next_start_line")
    for rule in rules:
        assert rule in snapshot


def test_factory_assembles_controls_and_budget_without_touching_core() -> None:
    """工厂是唯一装配入口:工具全集 / Hook / 护栏 / persona / 预算一次配齐。"""
    policy, tools = _assembly()
    agent = build_coding_agent(TestModel(["完成"]), tools, policy)

    assert type(agent) is Agent, "不得子类化 Agent——装配件只用 core 原生声明面"
    assert agent.name == CODING_AGENT_NAME
    assert agent.instructions == DEFAULT_INSTRUCTIONS
    assert [item.spec.name for item in agent.tools] == EXPECTED_TOOLS
    assert len(agent.system_sources) == 1
    source = agent.system_sources[0]
    assert type(source) is StaticSkill and source.name == PERSONA_NAME
    assert source.text == CODING_PERSONA  # type: ignore[attr-defined]
    assert CODING_PERSONA not in agent.instructions  # 宿主声明位与产品规范位分离
    assert [type(hook) for hook in agent.hooks] == [SafetyHook, TodoBindingHook]
    assert [type(rail) for rail in agent.guardrails] == [SafetyTextGuardrail]
    assert agent.max_turns == DEFAULT_MAX_TURNS

    cfg = default_run_config()
    assert cfg.max_turns == DEFAULT_MAX_TURNS
    assert cfg.token_budget == DEFAULT_TOKEN_BUDGET
    assert cfg.model_dump_json().find("TodoBoard") == -1  # 运行配置不夹带运行时引用


async def test_testmodel_drives_correct_tool_selection_and_persona_injection(
    tmp_path: Path,
) -> None:
    """脚本驱动:glob → read_file → todo_add,顺序与规范一致,persona 进 system 常量区。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "中文.py").write_text("发条供力\n", encoding="utf-8")
    policy, tools = _assembly(tmp_path)
    model = TestModel(
        [
            _calls(("c1", "glob", {"pattern": "src/*.py"})),
            _calls(("c2", "read_file", {"path": "src/中文.py"})),
            _calls(("c3", "todo_add", {"title": "读代码"})),
            "看清了上下文,可以开始改代码。",
        ]
    )
    agent = build_coding_agent(model, tools, policy)
    sink = ListSink()
    result = await Runner(sink=sink).run(
        agent, "先看清代码再动手", deps=TodoBoard(), cfg=default_run_config()
    )

    assert result.status == "finished"
    model.assert_exhausted()
    assert [event.payload["name"] for event in sink.of_type("tool_call")] == [
        "glob",
        "read_file",
        "todo_add",
    ]
    assert all(not event.payload["result"]["is_error"] for event in sink.of_type("tool_call"))
    systems = [m.text_content() for m in model.last_call.messages if m.role == "system"]
    assert systems == [f"{DEFAULT_INSTRUCTIONS}\n\n{CODING_PERSONA}"]
    assert [spec.name for spec in model.last_call.tools] == EXPECTED_TOOLS


def test_recorded_fixture_is_complete() -> None:
    fixture = load_fixture(REPLAY_FIXTURE)
    assert fixture.schema_version == 2
    assert (fixture.provider, fixture.model, fixture.case) == (
        "testmodel",
        "scripted",
        "coding-agent",
    )
    expected = fixture.expected
    assert expected is not None and expected.prompt
    assert expected.instructions == DEFAULT_INSTRUCTIONS
    assert "tool_call" in expected.event_types
    assert len(fixture.interactions) == 2
    assert fixture.interactions[0].request.tool_names == EXPECTED_TOOLS
    assert fixture.interactions[0].request.tools_digest
    assert fixture.interactions[0].response.message.tool_calls[0].name == "todo_list"


def test_strict_replay_reproduces_recorded_run() -> None:
    """回放:同一份装配件 + 同一 prompt / deps / cfg,请求指纹逐次对齐。"""
    fixture = load_fixture(REPLAY_FIXTURE)
    assert fixture.expected is not None
    model = ReplayModel(fixture)
    policy, tools = _assembly()
    agent = build_coding_agent(model, tools, policy)
    sink = ListSink()

    result = Runner(sink=sink).run_sync(
        agent,
        fixture.expected.prompt or "",
        deps=TodoBoard(),
        cfg=default_run_config(),
    )

    assert result.status == "finished"
    assert [event.type for event in sink.events] == fixture.expected.event_types
    assert result.usage == fixture.expected.total_usage
    assert result.finish_reason == fixture.expected.finish_reason
    assert result.message is not None
    assert result.message.text_content() == fixture.expected.message_text
    assert model.requests[0] == fixture.interactions[0].request
    assert model.requests[0].tool_names == EXPECTED_TOOLS


def _replay_with(agent: Agent, prompt: str) -> None:
    Runner().run_sync(agent, prompt, deps=TodoBoard(), cfg=default_run_config())


@pytest.mark.parametrize("drift", ["persona", "tool_description"])
def test_strict_replay_rejects_prompt_and_tool_drift(drift: str) -> None:
    """主动注入漂移:证明 strict 回放不是装饰,提示词 / 工具描述改一个字就红。"""
    fixture = load_fixture(REPLAY_FIXTURE)
    assert fixture.expected is not None
    prompt = fixture.expected.prompt or ""
    policy, tools = _assembly()

    if drift == "persona":
        changed = build_coding_agent(ReplayModel(fixture), tools, policy).model_copy(
            update={
                "system_sources": [
                    StaticSkill(name=PERSONA_NAME, text=f"{CODING_PERSONA}\n9. 追加的一条规范。")
                ]
            }
        )
    else:
        first = replace(
            tools[0],
            spec=tools[0].spec.model_copy(update={"description": f"{tools[0].spec.description}!"}),
        )
        changed = build_coding_agent(ReplayModel(fixture), [first, *tools[1:]], policy)

    with pytest.raises(AgentRunError, match="回放请求漂移"):
        _replay_with(changed, prompt)
