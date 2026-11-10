"""T12-5:server 装配 mainspring-memory(可选增强)。

三条硬验收:
1. 装配纯度:attach_memory 扩展副本返回,原 Agent 不动;未启用时记忆模块不被
   import(CI extras 隔离矩阵:no mainspring-memory 档跳过本文件);
2. 跨会话偏好存取:session1 里 remember 写入,session2 的模型请求 system 区
   可见召回(测试模型捕获请求断言;InMemoryBackend 同进程跨会话共享一份数据);
3. 偏好变更不进运行时快照:注入发生在请求视图组装期——history 快照(store
   持久化消息投影)不含召回片段,Session 未被污染。
"""

from __future__ import annotations

import json
from typing import Any

from httpx import ASGITransport, AsyncClient
from mainspring.agent import Agent
from mainspring.model import ModelResponse, TestModel
from mainspring.types import Message, ToolCall, Usage
from mainspring_memory import InMemoryBackend
from mainspring_server import create_app
from mainspring_server.memory_assembly import attach_memory


def _calls_response(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        message=Message(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(id=call_id, name=name, arguments=json.dumps(args, ensure_ascii=False))
            ],
        ),
        usage=Usage(),
        finish_reason="tool_calls",
    )


def _make_app(model_responses: list[Any], backend: InMemoryBackend) -> tuple[Any, TestModel]:
    """记忆装配验收底座:attach_memory 扩展最小 Agent,REST 全链路驱动。"""
    model = TestModel(model_responses)
    agent = attach_memory(
        Agent(name="memory-test", instructions="测试助手", model=model),
        backend,
    )
    from mainspring.runner import Runner

    app = create_app(runner=Runner(), agent=agent)
    return app, model


async def test_attach_memory_extends_copy_keeps_original() -> None:
    backend = InMemoryBackend()
    base = Agent(name="base", instructions="测试助手", model=TestModel([]))
    augmented = attach_memory(base, backend)
    assert [tool.spec.name for tool in augmented.tools] == ["remember"]
    assert augmented.system_sources[-1].name == "memory"
    assert base.tools == []  # 原 Agent 不动:装配不可变口径与 core 一致
    assert base.system_sources == []


async def test_cross_session_preference_recall_and_no_snapshot_pollution() -> None:
    backend = InMemoryBackend()
    app, model = _make_app(
        [
            _calls_response("c1", "remember", {"content": "用户偏好深色主题"}),
            "已记下偏好",
            "按你的偏好办好了",
        ],
        backend,
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.post("/sessions", json={"session_id": "sess_a"})
        run1 = await client.post(
            "/runs", json={"message": "记住我喜欢深色主题", "session_id": "sess_a"}
        )
        assert run1.status_code == 202, run1.text
        channel1 = app.state.ms.registry.get(run1.json()["run_id"])
        await channel1.task

        await client.post("/sessions", json={"session_id": "sess_b"})
        run2 = await client.post(
            "/runs", json={"message": "我偏好什么主题?", "session_id": "sess_b"}
        )
        assert run2.status_code == 202, run2.text
        channel2 = app.state.ms.registry.get(run2.json()["run_id"])
        await channel2.task

        # 验收 3:history 快照只有 user/assistant 两轮原文,召回片段与偏好内容
        # 都不在持久化消息里(Session 未被污染;remember 的调用在 sess_a 属正常
        # 对话事实,与「注入片段不落快照」是两回事)
        hist = await client.get("/sessions/sess_b/history")
        assert hist.status_code == 200, hist.text
        messages = hist.json()["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert "长期记忆" not in json.dumps(messages, ensure_ascii=False)
        assert "深色主题" not in json.dumps(messages, ensure_ascii=False)

    model.assert_exhausted()
    # 验收 2:跨会话召回——run2 的模型请求 system 区含偏好(请求视图组装期注入;
    # run1 占两次模型调用:工具轮 + 收尾轮,run2 的调用从 index 2 起)
    run2_calls = model.calls[2:]
    assert len(run2_calls) == 1
    system_texts = [
        message.text_content() for message in run2_calls[0].messages if message.role == "system"
    ]
    assert any("深色主题" in text for text in system_texts), system_texts
