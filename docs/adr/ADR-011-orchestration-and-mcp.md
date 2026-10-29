# ADR-011:编排与 MCP 外挂化

- 状态:已接受(2026-10-29)
- 背景:图编排(workflow)与 MCP 是高频生态诉求,但放进 core 会显著抬升学习成本与依赖面。
- 决策:两者均做外挂:mainspring-workflow(图编排 / supervisor / fan-out / handoff)、mainspring-mcp(MCP client);core 只留「工具源可插拔」的注册口。否掉 core 内置图引擎(90% 场景用不到)与 MCP 进 core(依赖多,违背轻量)。
- 后果:外挂独立发版、可整体移除(T4-5 CI 守卫逐个卸载,core 全绿);core 对 MCP / workflow 零感知。
