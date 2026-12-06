"""T6-3 示例:长期记忆跨会话生效(写入 + 召回)。

场景拆成两次独立 run(各自新 session,后端同一份记忆库):

    run 1(写入):用户告诉 agent 自己的偏好,agent 调用 remember 工具显式存入;
    run 2(召回):换一个全新 session,MemoryRecall 在 run 开始时检索记忆库、把已知
    偏好注入 system 常量区,agent 直接答出偏好——**它没有查任何工具,也没有任何
    对话历史**,记忆完全来自注入。

这正是 ADR-002「记忆不进 core、复用现成装配点」的形态:写入走 Tool,召回走
SystemFragmentSource(T7-1 正名,原 SkillSource),core 装配点零新增。

运行(零 API 成本,回放已提交的真实模型响应):
    uv run python examples/memory_demo.py                 # 默认 replay
    uv run python examples/memory_demo.py --mode live     # 本机 Ollama 真跑
    uv run python examples/memory_demo.py --mode record   # 真跑并重录夹具

复用为脚手架:换 InMemoryBackend 为 SqliteBackend(记忆落盘、跨进程存活)、改
instructions 与两个 PROMPT 即可;replay / live / record 三档骨架不用动。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from mainspring import Agent, Runner
from mainspring.model import ChatModel, ModelProfile
from mainspring.providers.ollama import create_model
from mainspring.testing import (
    RecordingModel,
    ReplayModel,
    load_fixture,
    new_fixture,
    save_fixture,
)
from mainspring.types import RunEvent
from mainspring_memory import (
    InMemoryBackend,
    MemoryRecall,
    MemoryRecord,
    MemoryScope,
    build_memory_tools,
)

PROVIDER = "ollama"
MODEL = "qwen3:14b"
CASE = "memory_demo"
FIXTURE = Path(__file__).with_name("fixtures") / f"{CASE}.json"

PROFILE = ModelProfile(
    model=MODEL,
    context_window=8192,
    supports_tools=True,
    # 串行执行工具:两条 remember 的写入顺序决定召回时的注入顺序,并行时完成
    # 顺序随平台线程调度漂移,回放 fingerprint 会在 Linux 上误报请求漂移。
    supports_parallel_tool_calls=False,
)

# run 1:教 agent 记住;run 2:全新 session 验证召回。两句话刻意不重叠,
# run 2 的答案只能来自记忆注入,不可能是上下文顺延。
PROMPT_WRITE = "请记住我的两条使用偏好:界面颜色上我偏好深色主题;代码注释我偏好中文。"
PROMPT_RECALL = "根据你已知的关于我的偏好,推荐一套适合我的编辑器配色与注释语言,并说明理由。"


class _SequencedBackend(InMemoryBackend):
    """示例专用:时间戳按写入序严格递增,消除时钟精度差异。

    Windows 的 time.time() 分辨率约 15.6ms,两条记忆常拿到同一时间戳,召回顺序
    退化成字典插入序;Linux 时间戳不同,倒序结果相反——回放请求指纹会跨平台漂移。
    用显式序号替代时钟,示例在 Windows / Linux 上产出同一份请求。
    """

    def __init__(self) -> None:
        super().__init__()
        self._tick = 0

    async def add(self, record: MemoryRecord) -> MemoryRecord:
        self._tick += 1
        stamped = record.model_copy(
            update={"created_at": float(self._tick), "updated_at": float(self._tick)}
        )
        return await super().add(stamped)


class EventLog:
    """只收示例关心的几类事件:工具调用、运行终态、压缩。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    async def emit(self, event: RunEvent) -> None:
        if event.type == "tool_call":
            result = event.payload.get("result") or {}
            flag = "is_error" if result.get("is_error") else "ok"
            self.lines.append(f"tool_call {event.payload.get('name')} ({flag})")
        elif event.type == "run_finished":
            self.lines.append(f"run_finished {event.payload.get('finish_reason')}")


def _live_model() -> ChatModel:
    return create_model(MODEL, profile=PROFILE)


def _replay_model() -> ChatModel:
    fixture = load_fixture(FIXTURE)
    model = ReplayModel(fixture)
    # 回放侧按录制时的模型画像重建:ReplayModel 自带的「云端全能」画像不能代表
    # 本地模型,否则能力分派与请求指纹都对不上(T5-2 三例同款处理)。
    model.profile = PROFILE
    return model


def _write_agent(model: ChatModel, backend: InMemoryBackend) -> Agent:
    """run 1:只有写入通道。remember 进 tools,T2 管控对它一视同仁。"""
    return Agent(
        name="memory-write",
        instructions=(
            "你是长期记忆助手。用户告诉你关于他本人的偏好时,调用 remember 工具"
            "逐条记住,content 要写成完整自包含的陈述,然后确认记住了什么。"
        ),
        model=model,
        tools=build_memory_tools(backend),
        max_turns=8,
    )


def _recall_agent(model: ChatModel, backend: InMemoryBackend) -> Agent:
    """run 2:只有召回通道。MemoryRecall 在 run 开始时检索注入,无工具、无历史。"""
    return Agent(
        name="memory-recall",
        instructions=(
            "你是长期记忆助手。system 里可能带有关于当前用户的已知记忆,"
            "回答时优先依据这些记忆,并在用到时自然提及。"
        ),
        model=model,
        system_sources=[MemoryRecall(backend)],
        max_turns=4,
    )


async def run(mode: str) -> int:
    fixture = None
    if mode == "replay":
        model = _replay_model()
    else:
        model = _live_model()
        fixture = new_fixture(provider=PROVIDER, model=MODEL, case=CASE)
        model = RecordingModel(model, fixture)

    backend = _SequencedBackend()
    sink = EventLog()  # 两次 run 共用事件流
    runner = Runner(sink=sink)

    print("== run 1:写入(新 session)==")
    write = await runner.run(_write_agent(model, backend), PROMPT_WRITE)
    print("\n== run 2:召回(又一个全新 session,无历史无工具)==")
    recall = await runner.run(_recall_agent(model, backend), PROMPT_RECALL)

    for line in sink.lines:
        print(f"  {line}")

    print("\n== 记忆库现状 ==")
    records = await backend.list(MemoryScope())
    for record in records:
        print(f"  - {record.content} (metadata={record.metadata})")

    print("\n== run 2 终答(应引用注入的记忆)==")
    print(f"  {recall.message.text_content().strip()[:400]}")

    if mode == "record" and fixture is not None:
        save_fixture(fixture, FIXTURE)
        print(f"\n夹具已写入 {FIXTURE}({len(fixture.interactions)} 次模型调用)")

    ok = write.status == "finished" and recall.status == "finished" and len(records) >= 1
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="长期记忆跨会话示例(写入 + 召回)")
    parser.add_argument(
        "--mode",
        choices=["replay", "live", "record"],
        default="replay",
        help="replay=回放夹具(零 API,CI 用);live=真机;record=真机并重录夹具",
    )
    args = parser.parse_args()
    return asyncio.run(run(args.mode))


if __name__ == "__main__":
    sys.exit(main())
