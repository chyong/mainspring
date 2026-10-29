# ADR-002:长期记忆 v1 不进 core

- 状态:已接受(2026-10-29)
- 背景:跨会话记忆是常见诉求,但检索、淘汰、治理复杂度高;v1 目标是「能跑、能管、能换」。
- 决策:长期记忆 v1 不进 core,仅留 MemoryStore Protocol 占位(session 层旁);实现留外挂或 v2。
- 后果:core 零记忆负担;接口已在 Protocol 层预留,后续扩展不动 core。
