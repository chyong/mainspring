# mainspring-memory

长期记忆外挂(M5):可插拔后端 + 语义召回 + 模型可调用的 `remember` 工具。记忆不进 core。

## 安装

```bash
pip install mainspring-memory
```

## 用法

```python
from mainspring_memory import InMemoryBackend, MemoryRecall, MemoryRecord, MemoryScope

backend = InMemoryBackend()
await backend.add(MemoryRecord(content="用户偏好深色模式"))

hits = await backend.search(MemoryScope(), "深色模式")
agent = Agent(..., fragment_sources=[MemoryRecall(backend)])
```

单文件场景用 `SqliteBackend`;`mainspring-memory[postgres]` 提供 asyncpg 后端,可与会话同库。
宿主注入 embedder 时,`SemanticBackend` 可把任意后端包装成向量召回。

mainspring 工作区成员,与 [core](https://github.com/mainspring-dev/mainspring) 同源。MIT。
