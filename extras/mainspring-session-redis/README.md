# mainspring-session-redis

Redis 会话后端 + RunCheckpoint 实现(T4-3)。实现 core 的两个 Protocol,与 SQLite 外挂共用
同一套接口契约测试(`tests/test_session_backends.py`),换后端只改 yaml。

## 用法

```python
from mainspring_session_redis import open_redis, backend_factory

store, checkpoint = open_redis("redis://:mainspring@127.0.0.1:6379/0")
await store.append("s1", [Message(id="m1", role="user", content="你好")])
```

yaml 装配(core 不反向依赖外挂:工厂由调用方注入):

```yaml
session:
  backend: redis
  url: redis://:mainspring@127.0.0.1:6379/0
```

```python
runner = build_runner(config, backends={"redis": backend_factory}, checkpoint=checkpoint)
```

`url` 缺省取 `MAINSPRING_SESSION_REDIS_URL`,再缺省用 compose 默认地址。

## 设计要点

1. **幂等 append 用 Lua 脚本原子收口**:一次往返内完成「查 Message.id 是否已存在 + 追加」,
   多 worker 并发写同一 session 不会出现检查与写入之间的竞态;`Message.id` 为 NULL 时照写不去重。
2. **快照存 hash**:`payload / status / saved_at` 三字段,`save_step` 整包覆盖。
3. **条件写 `save_step_if`**:带期望状态的 CAS,approve / deny 跨进程竞态下只有一方能把挂起
   run 从 `pending` 推进(RunCheckpoint 契约之外的扩展能力,SQLite / Postgres 同样提供)。
4. **key 带 hash tag** `{session_id}` / `{run_id}`:同一会话/运行的多把 key 落同一 slot,
   Redis Cluster 下 Lua 脚本仍合法。
5. **客户端懒连接**:yaml 装配阶段不依赖 Redis 在线;`aclose()` 关闭共享客户端。

## 验收

- `docker compose up -d redis` 后跑 `pytest tests/test_session_backends.py -k redis`;
- 覆盖:append 幂等 / NULL 不去重 / 会话隔离与删除 / 快照八要素 roundtrip / 覆盖写 /
  并发双写 / 条件写单赢家;
- core 零反向依赖由 import-linter 守护。
