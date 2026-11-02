"""T3-3 官方示例:主备降级演练(零 API key,全靠本机 Ollama)。

运行:
    uv sync
    uv run python examples/fallback_failover.py

两个场景,回答两个不同的问题:

    场景 A「该降级时降级」  主模型端点指向一个没人监听的端口 → 连接层失败
        (server_error,可降级)→ FallbackModel 自动切到本机 Ollama,
        回答正常产出,trace 里出现一条 model_fallback。之后主模型进入冷却窗口,
        第二次调用连试都不试,但审计仍留一条 reason="cooldown" 的记录。

    场景 B「不该降级时不降级」主模型换成一个**能连上但模型不存在**的端点
        → Ollama 返回 404(invalid_request,不可降级)→ 直接抛错,不浪费一次备选调用。
        这就是 T2-9 错误分类表在这里的意义:换一家重试解决不了「请求本身非法」。

事件都在本进程里打出来,不依赖 OTel 外挂;演练脚本只用公开 API。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from mainspring import Runner
from mainspring.config import build_agent, build_run_config, build_runner, load_config_file
from mainspring.errors import ModelAPIError
from mainspring.model import FallbackModel
from mainspring.providers.ollama import create_model as ollama_model
from mainspring.types import RunEvent

ROOT = Path(__file__).resolve().parents[1]
DEAD_ENDPOINT = "http://127.0.0.1:9/v1"  # 没人监听的端口:连接层立即失败
PRIMARY_MODEL = "qwen3.5:9b"
BACKUP_MODEL = "qwen3:14b"


class Pretty:
    """只打关键事件,输出读得下去。"""

    def __init__(self) -> None:
        self.events: list[RunEvent] = []

    async def emit(self, event: RunEvent) -> None:
        self.events.append(event)
        if event.type == "model_fallback":
            payload = event.payload
            print(
                f"  [model_fallback] {payload['from_model']} → {payload['to_model']}"
                f"  ({payload['error_type']}, reason={payload['reason']})"
            )
        elif event.type == "llm_call":
            print(f"  [llm_call] {event.payload['model']} usage={event.payload['usage']}")
        elif event.type == "run_finished":
            print(f"  [run_finished] {event.payload['finish_reason']}")


def _backup_model() -> Any:
    return ollama_model(BACKUP_MODEL, base_url="http://127.0.0.1:11434/v1")


async def scenario_a() -> int:
    print("== 场景 A:主模型端点不可达(server_error)→ 自动降级 ==")
    primary = ollama_model(
        PRIMARY_MODEL,
        base_url=DEAD_ENDPOINT,
        settings=load_config_file(ROOT / "mainspring.yaml").model.settings,
    )
    # 链上第一段是主模型,其余按序为备选;cooldown 是失败段的免试窗口(秒),
    # 窗口内后续调用直接跳过它,但仍留一条 reason="cooldown" 的降级记录供审计
    chain = FallbackModel(primary, _backup_model(), cooldown=60.0)
    print(f"  降级链 = {chain.chain}(主模型 base_url 指向 {DEAD_ENDPOINT})")

    config = load_config_file(ROOT / "mainspring.yaml")
    runner: Runner = build_runner(config)
    runner.sink = Pretty()
    agent = build_agent(config)
    agent.model = chain
    agent.max_turns = 4

    result = await runner.run(
        agent, "用一句话说明什么是熔断降级。", cfg=build_run_config(config.run)
    )
    print(f"  回答 = {(result.message.text_content() if result.message else '')[:80]}")
    print(f"  status={result.status} finish_reason={result.finish_reason}")
    print(f"  真正切走的次数 = {chain.fallbacks_taken}")
    print(f"  主模型剩余冷却 = {chain.cooldown_remaining(PRIMARY_MODEL):.0f}s")

    print("\n  -- 冷却窗口内的第二次调用 --")
    runner.sink = Pretty()
    result = await runner.run(agent, "再说一句。", cfg=build_run_config(config.run))
    print(f"  回答 = {(result.message.text_content() if result.message else '')[:80]}")
    print("  => 主模型一次都没被调用(冷却跳过),但审计仍留 cooldown 记录。\n")
    return 0


async def scenario_b() -> int:
    print("== 场景 B:请求本身非法(invalid_request)→ 不降级,直接上抛 ==")
    primary = ollama_model("no-such-model:0b")  # 端点可达,模型不存在 → Ollama 404
    chain = FallbackModel(primary, _backup_model(), cooldown=60.0)

    config = load_config_file(ROOT / "mainspring.yaml")
    runner: Runner = build_runner(config)
    runner.sink = Pretty()
    agent = build_agent(config)
    agent.model = chain

    try:
        await runner.run(agent, "随便说一句。", cfg=build_run_config(config.run))
    except ModelAPIError as exc:
        print(f"  按预期失败:{exc.error_type}(status={exc.status_code}){str(exc)[:70]}")
        print(f"  各段失败次数 = {chain.failures}(备选一次都没被调用)")
        print("  => 404 就是「请求本身非法」,换一家也一样错:分类表直接拦掉降级。")
    return 0


async def main() -> int:
    await scenario_a()
    await scenario_b()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
