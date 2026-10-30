# mainspring-session-postgres

Postgres 会话后端 + RunCheckpoint 实现(T4-3)。实现 core 的两个 Protocol,与 SQLite 外挂共用
同一套接口契约测试(`tests/test_session_backends.py`),换后端只改 yaml。

## 用法

```python
from mainspring_session_postgres import open_postgres, backend_factory

store, checkpoint = open_postgres(
    "postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring"
)
await store.append("s1", [Message(id="m1", role="user", content="你好")])
```

yaml 装配(core 不反向依赖外挂:工厂由调用方注入):

```yaml
session:
  backend: postgres
  url: postgresql://mainspring:mainspring@127.0.0.1:5432/mainspring
```

```python
runner = build_runner(config, backends={"postgres": backend_factory}, checkpoint=checkpoint)
```

`url` 缺省取 `MAINSPRING_SESSION_POSTGRES_DSN`,再缺省用 compose 默认 DSN。

## 设计要点

1. **幂等 append 靠唯一约束** `(session_id, message_id)` + `ON CONFLICT DO NOTHING`;
   Postgres 唯一索引对 NULL 不去重,与 MemoryStore / SQLite「id=NULL 照写」语义一致。
2. **快照整包落表**:`INSERT ... ON CONFLICT (run_id) DO UPDATE`,并发写同一 run 由唯一约束
   串行化,不会产生半截快照。
3. **条件写 `save_step_if`**:`UPDATE ... WHERE status = 期望值` 的 CAS,approve / deny 跨进程
   竞态下只有一方成功(RunCheckpoint 契约之外的扩展能力,Redis / SQLite 同样提供)。
4. **表名带前缀** `ms_messages` / `ms_runs`,与同库其他业务表隔离。
5. **连接池懒初始化**:yaml 装配阶段不依赖 Postgres 在线;`aclose()` 关闭共享连接池。

## 验收

- `docker compose up -d postgres` 后跑 `pytest tests/test_session_backends.py -k postgres`;
- 覆盖:append 幂等 / NULL 不去重 / 会话隔离与删除 / 快照八要素 roundtrip / 覆盖写 /
  并发双写 / 条件写单赢家;
- core 零反向依赖由 import-linter 守护。
