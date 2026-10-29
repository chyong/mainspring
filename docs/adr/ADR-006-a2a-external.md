# ADR-006:A2A 互操作走外挂

- 状态:已接受(2026-10-29)
- 背景:agent 间互操作(A2A)协议生态仍在演进,v1 全量跟进成本高且易随协议漂移返工。
- 决策:A2A 走外挂(mainspring-a2a);core 不实现协议,仅保证底座可用——RunCheckpoint.pending + RunEvent.run_id 已构成任务生命周期与断点恢复的公共底座。
- 后果:core 不背协议兼容包袱;外挂可独立跟进协议演进,接入不改 core。
