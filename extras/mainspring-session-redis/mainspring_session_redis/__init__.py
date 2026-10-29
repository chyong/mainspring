"""mainspring-session-redis:Redis 会话后端(实现由 T4-3 落地)。

与 SQLite 外挂共用同一套接口契约测试;多实例(多 worker 连同一 Redis)需分布式锁
(SET NX 等),接口不变(§2.9)。Redis 实例由 docker compose 一键起(T0-5)。
"""
