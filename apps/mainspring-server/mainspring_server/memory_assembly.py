"""server 装配 mainspring-memory(T12-5,可选增强)。

装配点纪律:create_app 保持装配无关(收已构建 Agent),记忆资产由 dev 入口
(__main__.py)按 ``--memory-db`` 显式启用后经本模块接入;未启用时本模块
不被 import(extras 缺失不影响默认装配)。前端不感知存储细节:remember 工具
与召回片段走既有 AG-UI / 协议面,零新端点零新事件。

接入面(M5 资产直用,core 零改动):

- 写入走 ``build_memory_tools(backend)`` 的 remember 工具(进 Agent.tools,
  模型自主调用,受 T2 管控一视同仁:allowed_tools / 审批 / Hook);
- 召回走 ``MemoryRecall(backend)``(SystemFragmentSource 的记忆领域包装,
  run 开始时注入 system 常量区,享受 keep_system 永不压缩)。

隔离口径(验收第 2 条):注入发生在「请求视图」组装期,Session 里的原文
一字不动——偏好变更与召回片段都不进运行时快照(压缩只改请求视图的同一契约)。
"""

from __future__ import annotations

from mainspring.agent import Agent
from mainspring_memory import MemoryBackend, MemoryRecall, build_memory_tools

__all__ = ["attach_memory"]


def attach_memory(agent: Agent, backend: MemoryBackend) -> Agent:
    """把记忆资产接进已构建 Agent:remember 工具进工具表,MemoryRecall 进 system 源。

    Agent 是 pydantic 模型:``model_copy`` 生成新实例返回,原 Agent 不被改动
    (装配不可变口径与 core 一致);同一 backend 实例同时供写入(工具)与
    召回(片段源),跨会话偏好存取共享一份数据。
    """
    return agent.model_copy(
        update={
            "tools": [*agent.tools, *build_memory_tools(backend)],
            "system_sources": [*agent.system_sources, MemoryRecall(backend)],
        }
    )
