"""T15-⑬ 联网开关端到端:装配双变体 + POST /runs 请求级 web 字段路由。

三层硬验收:
1. 装配层:build_general_agent(web=False) 精准剔除 web_search / web_fetch,
   其余工具原样保留;两变体可共享同一模型客户端;
2. REST 层:POST /runs 按请求级 web 字段选装 agent(RecordingRunner 捕获
   spawn 实参做身份断言);缺省字段走默认装配,协议形状向后兼容;
3. 冲突口径:--no-web 下请求 web:true、--no-tools 下请求 web:false 都是
   显式 422——不做静默忽略,静默会让人误以为开关生效了。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring.config import MainspringConfig, ModelConfig
from mainspring.model import TestModel
from mainspring.runner import Runner
from mainspring_coding_tools import SafetyPolicy
from mainspring_server import create_app

# 装配入口注入 sandbox 引擎:外挂缺失即整文件跳过,不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
from mainspring_server.__main__ import build_general_agent


def _config() -> MainspringConfig:
    # provider/model 是纯数据装载位,本文件从不真正 build_model(model 显式注入)
    return MainspringConfig(model=ModelConfig(provider="test", model="test"))


def _variant(*, web: bool) -> Any:
    model = TestModel(["你好"])
    agent, _ = build_general_agent(_config(), policy=SafetyPolicy(Path.cwd()), model=model, web=web)
    return agent


class RecordingRunner(Runner):
    """spawn 实参捕获:身份断言「这个 run 用的是哪个 agent 变体」。

    Runner.stream 是异步生成器函数——同步覆写先记录再返回原生成器,不改执行。
    """

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[Any] = []

    def stream(self, agent: Any, input: Any, **kwargs: Any) -> Any:
        self.seen.append(agent)
        return super().stream(agent, input, **kwargs)


def test_build_general_agent_web_flag_filters_web_tools(tmp_path: Path) -> None:
    """装配层:web=False 只剔 web 双件,其余 12 个工具原样保留。"""
    model = TestModel(["你好"])
    agent, _ = build_general_agent(_config(), policy=SafetyPolicy(tmp_path), model=model)
    offline, _ = build_general_agent(
        _config(), policy=SafetyPolicy(tmp_path), model=model, web=False
    )
    names = [t.spec.name for t in agent.tools]
    offline_names = [t.spec.name for t in offline.tools]
    assert "web_search" in names and "web_fetch" in names
    assert "web_search" not in offline_names and "web_fetch" not in offline_names
    assert len(offline_names) == len(names) - 2


def test_general_agent_instructions_carry_today() -> None:
    """T26:服务端装配注入当前日期锚点——日期类问题零工具调用可答。

    只在 build_general_agent(服务端)注入;core 回放链路不注入,
    否则 messages_digest 含消息全文,动态日期会让回放夹具每天过期。
    """
    from datetime import datetime

    agent, _ = build_general_agent(
        _config(), policy=SafetyPolicy(Path.cwd()), model=TestModel(["你好"])
    )
    now = datetime.now()
    weekday = "一二三四五六日"[now.weekday()]
    assert f"{now:%Y-%m-%d}" in agent.instructions
    assert f"星期{weekday}" in agent.instructions
    assert "不必联网查询" in agent.instructions


async def test_default_run_uses_online_agent() -> None:
    """缺省(不带 web 字段)= 默认联网装配,旧客户端协议零改动。"""
    online, offline = _variant(web=True), _variant(web=False)
    runner = RecordingRunner()
    app = create_app(runner=runner, agent=online, no_web_agent=offline)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/runs", json={"message": "hi"})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        channel = app.state.ms.registry.get(run_id)
        assert channel is not None
        await channel.task
    assert runner.seen == [online]


async def test_web_false_routes_to_offline_variant() -> None:
    """web:false 路由到无 web 变体;同进程两次请求各走各的装配。"""
    online, offline = _variant(web=True), _variant(web=False)
    runner = RecordingRunner()
    app = create_app(runner=runner, agent=online, no_web_agent=offline)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for payload, expected in (
            ({"message": "hi", "web": False}, offline),
            ({"message": "hi", "web": True}, online),
        ):
            response = await client.post("/runs", json=payload)
            assert response.status_code == 202, response.text
            channel = app.state.ms.registry.get(response.json()["run_id"])
            assert channel is not None
            await channel.task
            assert runner.seen[-1] is expected


async def test_web_true_on_hard_disabled_is_422() -> None:
    """--no-web 硬关:web:true 显式 422,不静默忽略。"""
    offline = _variant(web=False)
    app = create_app(runner=Runner(), agent=offline, no_web_agent=offline, web_hard_disabled=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/runs", json={"message": "hi", "web": True})
        assert response.status_code == 422
        assert "--no-web" in response.json()["detail"]
        # 关网请求在硬关下照常工作(默认装配本就无 web)
        ok = await client.post("/runs", json={"message": "hi", "web": False})
        assert ok.status_code == 202


async def test_web_false_without_tools_is_422() -> None:
    """--no-tools(纯对话装配):no_web_agent 未注入,web:false 显式 422。"""
    agent = _variant(web=True)
    app = create_app(runner=Runner(), agent=agent)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        response = await client.post("/runs", json={"message": "hi", "web": False})
        assert response.status_code == 422
        assert "--no-tools" in response.json()["detail"]
