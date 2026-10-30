"""mainspring —— 自研 Agent 框架 core 包。

发条供力、擒纵控速:自主运转、精密受控。
core 第三方依赖仅 pydantic + httpx(T0-1 红线);provider SDK 一律懒加载;
编排 / MCP / 会话后端 / OTel 均为 extras/ 下的独立外挂,可整体移除。

M0 已落地(2026-10-30):核心模块按下述归属填充完毕,词汇表 / 模型层 / 工具 / 循环 /
会话与追踪 / 配置装配均可用;M1 起在这些接缝上加管控能力(循环体冻结)。
各模块归属(2026-10-30 六轮终审定稿):

    types.py     统一词汇表:Message / Usage / RunEvent / 工具三件套 / HookVerdict /
                 PendingCall / RunSnapshot / RunConfig / RunContext(T1-1)
    model.py     ChatModel 抽象 + ModelSettings + RetryPolicy + Provider/ModelProfile +
                 Fallback/TestModel(T1-2 / T1-3 / T2-8 / T2-9 / T3-3)
    tool.py      @tool / ToolRegistry / 执行管道(三件套归 types.py)(T1-5)
    agent.py     Agent 声明 + SkillSource / StaticSkill 装配点(T1-6)
    runner.py    运行循环 + 终止条件 + resume / approve / deny(T1-6 / T2-7)
    session.py   Session / SessionStore Protocol + MemoryStore + RunCheckpoint Protocol
                 (T1-7 / T2-6;RunSnapshot 本体归 types.py)
    hooks.py     Hook Protocol + PermissionHook(T2-1 / T2-2;Guardrail 归 guardrails.py,
                 T2-3 新增文件)
    tracing.py   TracingSink Protocol + ConsoleSink(T1-7)
"""

__version__ = "0.1.0a0"

# T0-3 公开 API 预算守卫——双层口径(2026-10-30 接口复审定稿):
#   第一层:各模块显式 __all__,进 tests/test_public_api.py 的 EXPECTED_MODULE_ALL 快照(总量不限);
#   第二层:顶层重导出(本 __all__)≤ 20 个精选符号,定稿清单见测试 docstring,T1-x 逐卡填入。
from .agent import Agent, SkillSource, StaticSkill
from .model import ChatModel, ModelSettings
from .runner import RunConfig, Runner, RunResult
from .session import SessionStore
from .tool import tool
from .tracing import TracingSink
from .types import (
    HookVerdict,
    ImagePart,
    Message,
    Part,
    RunContext,
    TextPart,
    ToolCall,
    ToolResult,
    Usage,
)

__all__ = [
    "Agent",
    "ChatModel",
    "HookVerdict",
    "ImagePart",
    "Message",
    "ModelSettings",
    "Part",
    "RunConfig",
    "RunContext",
    "RunResult",
    "Runner",
    "SessionStore",
    "SkillSource",
    "StaticSkill",
    "TextPart",
    "ToolCall",
    "ToolResult",
    "TracingSink",
    "Usage",
    "tool",
]
