# 长期记忆:mainspring-memory 外挂(M5)

Agent 的「跨会话记忆」由独立外挂 [mainspring-memory](https://pypi.org/project/mainspring-memory/)
提供,core 一行不依赖(ADR-002:检索、淘汰、治理复杂度高,不进 core)。它复用 core 的两个
现成装配点,形态一句话说清:**写入走 Tool,召回走 SystemFragmentSource**(core 的 system
常量区片段源协议,M6 正名,原 SkillSource)。

```text
run 1(写入)                          run 2(召回,全新 session)
用户:「记住我的偏好」                 MemoryRecall.resolve(ctx)
  └─ remember 工具 → MemoryBackend        └─ 检索 MemoryBackend,命中注入
     (InMemory / SQLite)                    system 常量区(keep_system 不压缩)
                                          └─ 模型直接答出偏好,无需工具与历史
```

## 安装与组成

```bash
uv add mainspring-memory        # 或 pip install mainspring-memory
```

| 组件 | 角色 |
|---|---|
| `MemoryScope` | 命名空间:agent_id + user_id 精确二元组,多 agent / 多租户互不可见 |
| `MemoryRecord` | 一条记忆:id(同 id 幂等,先写者胜)/ content / metadata / 时间戳 |
| `MemoryBackend` | 存储抽象 Protocol:add / search / list / delete |
| `InMemoryBackend` | 进程内实现(测试 / 单进程) |
| `SqliteBackend` | SQLite 实现:FTS5 全文检索(中文逐字切词),无 FTS5 自动回退 LIKE |
| `MemoryRecall` | 召回:`Agent.system_sources` 装配,resolve 时检索注入 system |
| `build_memory_tools` | 写入:返回 `remember` 工具进 `Agent.tools`,模型自主调用 |

## 最小用法

```python
from mainspring import Agent, Runner
from mainspring_memory import InMemoryBackend, MemoryRecall, build_memory_tools

backend = InMemoryBackend()  # 换 SqliteBackend("memory.db") 即跨进程持久

writer = Agent(
    name="writer",
    instructions="用户告诉你他的偏好时,调用 remember 逐条记住。",
    model=model,
    tools=build_memory_tools(backend),        # 写入:模型自主调用 remember
)
reader = Agent(
    name="reader",
    instructions="回答时优先依据 system 里的已知记忆。",
    model=model,
    system_sources=[MemoryRecall(backend)],   # 召回:run 开始时检索注入 system
)
```

完整可跑示例见 [examples/memory_demo.py](https://github.com/mainspring-dev/mainspring/blob/main/examples/memory_demo.py):
run 1 教 agent 记两条偏好,run 2 换全新 session(无历史、无工具)直接答出。

## 写入的三条通道

1. **模型自主写**:`remember` 进 `Agent.tools`,模型 run 中调用;T2 管控对它一视同仁
   ——`allowed_tools` 白名单没放行就写不进,审计 Hook 照常留痕。
2. **宿主直写**:不经模型,`await backend.add(MemoryRecord(content=...))`,适合从
   Session 历史人工沉淀、导入外部资料。
3. **LLM 自动抽取**:v1 有意不做(需要额外模型调用与抽取 prompt);「宿主拿到
   Session 历史自行 add」就是它的接口位,等 v2 另立 ADR。

## 检索语义

- 查询与入库共用同一切词(casefold + 汉字逐字),「所有词元都命中」才算命中;
  FTS5 隐式 AND 与 LIKE 回退语义一致,契约用例三后端双跑。
- 命中按 `updated_at` 倒序取前 k 条;空 / 空白查询退化为「该 scope 最近 k 条」
  ——`MemoryRecall` 不给 query 时的兜底行为。
- `MemoryRecall` 的 query / scope 支持静态值或(异步)回调,按 `ctx.deps` 动态求值
  (RunContext 不携带 messages,deps 是用户上下文的正规通道)。

## 预算与权衡(必读)

记忆片段落 system 常量区,**注入量是硬成本**:结构性上界 = k x (max_chars + 列表
开销)。默认 k=5、单条截断 500 字符,最坏约 2.5 KB system 注入;条目调大前先想清楚
每次 run 都要付这笔 token。控制手段:

- 收紧 `k` / `max_chars`;
- scope 收窄到具体 user / agent,避免跨租户泛召回;
- 长期积累后定期治理(`list` + `delete` 清过期记忆),向量检索留 v2 接口位。

## 红线与边界

- core 零改动:记忆外挂可整体移除,卸载后核心测试套件全绿(CI `extras-isolation` 矩阵)。
- 幂等与拷贝纪律同 core SessionStore:同 id 跳过(先写者胜)、读返回深拷贝。
- v1 明确不做:向量检索、LLM 自动抽取、记忆淘汰策略。要这些,等 v2,别在外挂里加。
