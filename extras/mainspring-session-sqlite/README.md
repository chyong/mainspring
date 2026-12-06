# mainspring-session-sqlite

SQLite 会话后端 + RunCheckpoint 实现(T2-6):单文件、WAL、崩溃恢复、零额外依赖。

## 安装

```bash
pip install mainspring-session-sqlite
```

## 用法

```python
from mainspring_session_sqlite import open_sqlite

store, checkpoint = open_sqlite(".mainspring/session.db")

await store.append("session-1", [message])   # 按 Message.id 幂等去重
history = await store.load("session-1")

runner = Runner(store=store, checkpoint=checkpoint)
```

`append` 靠唯一索引 `(session_id, message_id)` 去重;快照整包落库,进程被 kill 后可从最后
一次提交恢复。把 `backend_factory` 注入 `mainspring.config.build_store`,即可在 YAML 里用
`session.backend: sqlite` 选中它。

mainspring 工作区成员,与 [core](https://github.com/mainspring-dev/mainspring) 同源。MIT。
