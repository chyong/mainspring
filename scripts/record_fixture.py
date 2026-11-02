"""用本机 Ollama 录一组真实响应,产出 CI 可回放的黄金样本(T2-8,零 API 成本)。

运行:
    uv run python scripts/record_fixture.py

产物:`tests/fixtures/{provider}/{model}/{case}.json`。录制内容 = 每次模型调用的请求指纹
+ 响应全文,外加这次 run 的事件序列与总用量。回放用例(tests/test_replay.py)用同一 prompt
与同名工具重跑,逐项比对——所以本脚本里的 prompt 与工具实现**不要随意改**,改了要重录。

为什么挑「两个工具 + 明确指令」:调用序列稳定、步数固定,回放才有可比性;温度固定 0。
"""

from __future__ import annotations

import sys
from pathlib import Path

from mainspring import Runner, tool
from mainspring.config import build_agent, build_run_config, load_config_file
from mainspring.model import ModelSettings
from mainspring.testing import ExpectedRun, RecordingModel, fixture_path, new_fixture, save_fixture
from mainspring.types import RunEvent

ROOT = Path(__file__).resolve().parents[1]
CASE = "quickstart"
PROMPT = "先调用 add 算 2+3,再调用 word_count 数 'mainspring' 的字符数,最后用一句话汇总。"
TEMPERATURE = 0.0  # 录制必须走确定性采样,否则每次重录的调用路径都不一样


class Collector:
    """安静收集事件(录制期间不刷屏),等价于测试里的 ListSink。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)


@tool
def add(a: int, b: int) -> int:
    """两数相加。"""
    return a + b


@tool
def word_count(text: str) -> int:
    """统计文本字符数。"""
    return len(text)


def main() -> int:
    """录一次 quickstart run 并落盘夹具;返回 0。

    流程:读 mainspring.yaml 装配 agent → 原模型外包一层 RecordingModel → 固定温度 0
    跑一次 → 把 run 级收尾(expected)与逐次模型调用(interactions)一并写入夹具。
    前置条件:yaml 指向的 provider 本机真实可用(如 Ollama 已起)——本脚本就是为
    生成 CI 回放素材而存在的,录出来的行为即黄金标准,质量取决于这一次 run。
    """
    config = load_config_file(ROOT / "mainspring.yaml")
    base_agent = build_agent(config, tools=[add, word_count])
    fixture = new_fixture(
        provider=base_agent.model.provider.name,
        model=base_agent.model.profile.model,
        case=CASE,
    )
    model = RecordingModel(base_agent.model, fixture)
    agent = base_agent.model_copy(
        update={"model": model, "model_settings": ModelSettings(temperature=TEMPERATURE)}
    )
    sink = Collector()
    runner = Runner(sink=sink)

    result = runner.run_sync(agent, PROMPT, cfg=build_run_config(config.run))

    # expected 与 interactions 是回放比对的两层:前者记 run 级收尾(事件序列 / 总用量 /
    # 终态 / 终答文本),后者记逐次模型调用的请求摘要与响应原文;任一层漂移回放即红
    fixture.expected = ExpectedRun(
        prompt=PROMPT,
        instructions=config.agent.instructions,
        temperature=TEMPERATURE,
        event_types=[event.type for event in sink.events],
        total_usage=result.usage,
        finish_reason=result.finish_reason,
        message_text=result.message.text_content() if result.message is not None else None,
    )
    path = fixture_path(ROOT / "tests" / "fixtures", fixture.provider, fixture.model, CASE)
    save_fixture(fixture, path)

    print(f"fixture 已写入 {path}")
    print(f"交互 {len(fixture.interactions)} 次,事件 {len(sink.events)} 条")
    print(f"用量 {result.usage.model_dump()}")
    print(f"终态 {result.finish_reason}: {fixture.expected.message_text}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
