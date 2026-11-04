# 长期记忆:写入 + 跨会话召回(T6-3)

同一个人,两次完全独立的 run(各自新 session、互不见对方的对话历史):第一次用户
报偏好,agent 调用 `remember` 工具显式写入记忆库;第二次换全新 session,`MemoryRecall`
在 run 开始时检索记忆库、把已知偏好注入 system 常量区,agent 直接答出偏好——它没查
任何工具,也没有任何上下文可顺延,记忆完全来自注入。

这就是 ADR-002「记忆不进 core」的落地形态:写入走 Tool,召回走 SystemFragmentSource
(M6 正名,原 SkillSource),core 装配点零新增;`mainspring-memory` 外挂可整体移除。

脚本:[memory_demo.py](memory_demo.py) · 夹具:[fixtures/memory_demo.json](fixtures/memory_demo.json)

## 运行

```bash
uv sync
uv run python examples/memory_demo.py            # 默认 replay:零 API
```

| 参数 | 说明 |
|---|---|
| `--mode replay` | 默认。回放夹具,CI 冒烟用 |
| `--mode live` | 本机 Ollama 真跑(`qwen3:14b`) |
| `--mode record` | 真跑并重录夹具 |

## 预期输出

```
== run 1:写入(新 session)==
  tool_call remember (ok)
  tool_call remember (ok)
  run_finished stop

== run 2:召回(又一个全新 session,无历史无工具)==
  run_finished stop

== 记忆库现状 ==
  - 用户偏好深色主题 (metadata={})
  - 用户偏好中文代码注释 (metadata={})

== run 2 终答(应引用注入的记忆)==
  根据您偏好深色主题和中文注释的特性,我为您推荐以下配置方案:
  1. 编辑器配色方案:Dark+(深色)…… 2. 注释语言方案:中文注释……
```

注意 run 2 的输出顺序:工具调用列表是空的(run 2 没注册任何工具),但答案精准引用了
run 1 存入的两条偏好——注入点在 system 常量区,先于模型生成。

## 代码走读

写入侧:工具工厂把后端闭进闭包,`remember` 进 `Agent.tools` 后就是普通工具,
T2 管控(白名单 / 审批 / Hook)对它一视同仁:

```python
backend = InMemoryBackend()                    # 换 SqliteBackend 即跨进程持久
agent = Agent(
    ...,
    tools=build_memory_tools(backend),         # 模型自主调用 remember 写入
)
```

召回侧:`MemoryRecall` 实现 core 的 `SystemFragmentSource`——run 开始时 `_build_system`
对每个 source 求值一次,片段落 system 常量区尾部,享受 keep_system 永不压缩;零命中返回
`[]`,不注入也不报错:

```python
agent = Agent(
    ...,
    system_sources=[MemoryRecall(backend)],    # run 开始时检索注入 system
)
```

调用方直写 API 不经模型,宿主代码里 `await backend.add(MemoryRecord(content=...))`
即可(比如从 Session 历史人工沉淀);LLM 自动抽取是有意留到 v2 的增强,不在 v1。

## 复用为脚手架

1. `InMemoryBackend` 换 `SqliteBackend("memory.db")`:记忆落盘,跨进程、跨重启存活;
2. 多租户给 `MemoryRecall(scope=...)` 与 `build_memory_tools(scope=...)` 传同一命名
   空间(静态 `MemoryScope`,或按 `ctx.deps` 动态求值的回调);
3. 生产上把 `remember` 加进 `allowed_tools` 白名单时想清楚:写记忆是低危但**可累积**
   的动作,更严格的用法是配审计 Hook 记录每次写入。

## 重录夹具

```bash
ollama serve && ollama pull qwen3:14b
uv run python examples/memory_demo.py --mode record
uv run python examples/memory_demo.py
```

两次 run 的模型响应录在同一条夹具里(按调用顺序回放);run 2 的请求指纹含注入后的
system 常量区,所以回放侧的记忆库状态必须与录制时一致——回放模式下 remember 工具
照常真实执行,这正是「工具真跑、只回放模型」的设计保证。
