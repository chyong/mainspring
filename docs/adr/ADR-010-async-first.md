# ADR-010:执行模型 —— async-first + run_sync 包装

- 状态:已接受(2026-10-29)
- 背景:框架执行模型须在「流式、并行工具、多 agent」场景下不成为二等公民。
- 决策:async-first:Runner.run / stream 原生 async;另给 run_sync 包装,脚本与 Notebook 友好(T1-8 处理事件循环边界,含 Windows Proactor 取消)。否掉同步优先方案。
- 后果:流式 / 并行工具 / 多 agent 是一等公民;同步入口作为薄包装存在,行为与 async 一致。
