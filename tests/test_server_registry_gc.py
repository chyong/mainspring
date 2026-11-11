"""T15-⑩:run 注册表 GC 验收。

此前 ``RunRegistry._channels`` 只增不减,每个通道永久持有 raw_events 与 AG-UI
缓冲,长驻进程下无界增长。本卡回收**已收口**的通道(双闸:TTL + 保留最近 N 条),
硬不变量:挂起 run(task 活着等审批)与活跃 run 永不回收;终态后 TTL 窗口内
重连 cursor 补发不受影响。HTTP 层用例验证「回收后 GET /runs/{id}/events 显式
404,不静默返回空流」。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring_server import create_app
from mainspring_server.streaming import RunChannel, RunRegistry


def _registry(**kw: Any) -> RunRegistry:
    return RunRegistry(**kw)


def _channel(registry: RunRegistry, run_id: str, *, terminal: bool = True) -> RunChannel:
    """手工造通道:terminal=True 即缓冲里已有终态事件(等价 run 跑完)。"""
    channel = registry.get_or_create(run_id)
    if terminal:
        channel.buffer.append({"type": "RUN_FINISHED"})
        channel._mark_ended()
    return channel


def _hang_task() -> asyncio.Task[None]:
    """永不结束的 task:模拟挂起 run(等审批)与活跃 run。"""
    return asyncio.create_task(asyncio.sleep(3600))


async def test_pending_run_never_swept() -> None:
    """硬不变量:挂起 run(task 活着)在 TTL=0、上限=0 下也永不回收。"""
    registry = _registry(max_finished=0, finished_ttl_s=0.0)
    pending = _channel(registry, "run_pending", terminal=False)
    pending.task = _hang_task()
    active = _channel(registry, "run_active", terminal=False)  # 尚未认领 task=None
    registry._sweep()
    assert registry.get("run_pending") is pending
    assert registry.get("run_active") is active


async def test_ttl_reclaims_ended_channel() -> None:
    """TTL 闸:超时回收,窗口内保留(重连补发窗口);回收后 get 返回 None。"""
    registry = _registry(finished_ttl_s=60.0)
    stale = _channel(registry, "run_old")
    stale._ended_since = time.monotonic() - 120.0  # 收口已 2 分钟,超过 60s TTL
    fresh = _channel(registry, "run_new")
    registry._sweep()
    assert registry.get("run_old") is None
    assert registry.get("run_new") is fresh

    registry.finished_ttl_s = 0.0  # 收紧后新收口者也被回收
    assert registry.get("run_new") is None


async def test_cap_keeps_recent_finished() -> None:
    """数量闸:超编时最老的先走,保留最近 max_finished 条;未结束的不占编。"""
    registry = _registry(max_finished=2, finished_ttl_s=3600.0)
    for index in range(4):
        channel = _channel(registry, f"run_{index}")
        channel._ended_since = time.monotonic() + index * 10  # 人为错开收口时刻
    keeper = _channel(registry, "run_live", terminal=False)  # 未结束:不占 finished 编制
    registry._sweep()
    assert registry.get("run_0") is None
    assert registry.get("run_1") is None
    assert registry.get("run_2") is not None
    assert registry.get("run_3") is not None
    assert registry.get("run_live") is keeper


async def test_task_done_without_terminal_event_is_ended() -> None:
    """兜底口径:task 结束但无终态事件(取消/异常)也算收口,首见 sweep 起算 TTL。"""
    registry = _registry(finished_ttl_s=60.0)
    zombie = _channel(registry, "run_zombie", terminal=False)
    zombie.task = _hang_task()
    zombie.task.cancel()
    await asyncio.gather(zombie.task, return_exceptions=True)
    assert not zombie.finished and zombie.ended
    assert registry.get("run_zombie") is zombie  # 首见:sweep 起算而非立即回收
    assert zombie._ended_since is not None  # 起算点已补上
    zombie._ended_since -= 120.0  # 时间推演:收口已超过 TTL
    assert registry.get("run_zombie") is None


async def test_http_reclaimed_run_returns_404() -> None:
    """HTTP 层:回收后 GET /runs/{id}/events 显式 404,不静默返回空流。"""
    model = TestModel(["你好"])
    agent = Agent(name="gc-test", instructions="测试", model=model)
    app = create_app(runner=Runner(), agent=agent)
    registry = app.state.ms.registry
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/runs", json={"message": "hi"})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        channel = registry.get(run_id)
        assert channel is not None
        await channel.task
        assert channel.finished
        registry.finished_ttl_s = 0.0  # 跑完才收紧:保留窗关闭后旧 run_id 显式 404
        assert (await client.get(f"/runs/{run_id}/events")).status_code == 404
