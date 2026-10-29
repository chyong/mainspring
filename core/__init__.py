"""mainspring —— 自研 Agent 框架 core 包。

发条供力、擒纵控速:自主运转、精密受控。
core 第三方依赖仅 pydantic + httpx(T0-1 红线);provider SDK 一律懒加载;
编排 / MCP / 会话后端 / OTel 均为 extras/ 下的独立外挂,可整体移除。

当前为 T0-1 monorepo 骨架,各模块由后续卡片填充:

    types.py     统一词汇表:Message / ToolCall / Usage / RunEvent(T1-1)
    model.py     ChatModel 抽象 + ModelSettings + Fallback/TestModel(T1-2)
    tool.py      @tool / ToolSpec / ToolRegistry / 执行管道(T1-5)
    agent.py     Agent 声明 + RunContext(T1-6)
    runner.py    运行循环 + RunConfig + 终止条件(T1-6)
    session.py   SessionStore Protocol + MemoryStore + RunCheckpoint(T1-7 / T2-6)
    hooks.py     Hook Protocol + Guardrail(T2-1)
    tracing.py   TracingSink Protocol + ConsoleSink(T1-7)
"""

__version__ = "0.1.0a0"

# T0-3 公开 API 预算守卫:core 公开 API ≤ 20 符号,
# 将在此显式定义 __all__ 并以 tests/test_public_api.py 符号快照锁定。
__all__: list[str] = []
