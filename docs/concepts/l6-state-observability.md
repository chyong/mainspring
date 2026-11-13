# L6 会话与观测:历史可续、过程可看、结果可回放

这一层不参与「怎么决策」,只负责三件事:把历史存下来、把过程发出去、把用量算清楚。

## 会话:一个 Protocol,四个后端

```python
class SessionStore(Protocol):
    async def load(self, session_id: str) -> list[Message]: ...
    async def append(self, session_id: str, messages: list[Message]) -> None: ...
    async def delete(self, session_id: str) -> None: ...
```

| 后端 | 安装 | 适用 |
|---|---|---|
| `MemoryStore` | core 内置 | 测试 / 单进程短会话 |
| SQLite | `mainspring-session-sqlite` | 单机持久化、崩溃恢复 |
| Redis | `mainspring-session-redis` | 多进程共享会话 |
| Postgres | `mainspring-session-postgres` | 团队级持久化 |

三个外挂后端与内置后端跑**同一套契约用例**;`append` 按 `Message.id` 幂等去重,
并发写用 `SessionBusy` 显式报冲突,不静默丢消息。

```python
runner = build_runner(config)
session = runner.session("user-42")         # 用 Runner.store 建 Session(同源规则)
result = runner.run_sync(agent, "继续上次的话题", session=session)
```

`RunCheckpoint` 是另一条独立路径:保存 `RunSnapshot`(全量消息 + 步号 + 待审批集合 + 原配置),
供 HITL 挂起与崩溃恢复使用。它和 `SessionStore` 是两件事——历史是 append-only,
快照是「run 停在哪」。

## 追踪:一个 Protocol,三种 sink

```python
class TracingSink(Protocol):
    async def emit(self, event: RunEvent) -> None: ...
```

| sink | 来源 | 用途 |
|---|---|---|
| `ConsoleSink` | core 内置 | 开发时逐行看事件 |
| `OTelSink` | `mainspring-otel` | 导出 OTLP,Jaeger 里看 span 树 |
| `FanoutSink` | `mainspring-otel` | 一条总线扇出多个 sink(控制台 + 成本 + OTel) |

**脱敏默认开启**:`redact_event` / `redact_payload` 把 `sk-*`、`Bearer *` 一类密钥片段替换掉;
OTel 导出层同样默认脱敏,需要原文时显式关闭。

事件 → span 的映射(OTel 外挂):

| 事件 | span |
|---|---|
| `run_started` / `run_finished` | 根 run span(含 `mainspring.run_id`) |
| `llm_call` | `chat <model> step=<n>` |
| `tool_call` | `tool <name> step=<n>` |
| `guardrail` / `hook` | 子 span(带 verdict) |
| `model_fallback` | 子 span(带 from / to) |

workflow 的虚拟根 run 没有对应真实 span 时,外挂合成 `mainspring.synthetic` 根,保证整棵树
有唯一祖先。

## 运维日志:事件的只读投影,不是第二事实源

事件此前只进 sink,T21 在 `_EventEmitter.emit` 这个唯一必经点把每条事件投影成一行
Python logging 日志(带 `[run=… step=…]` 前缀),模型交互、工具调用、Hook、护栏、
审批、终态因此都可 grep;事件面一字段未改,也不新增 `RunEvent.type`。

日志只打结构化元数据——prompt 正文、工具参数、工具结果正文、逐 token delta 一律不进日志,
payload 按白名单放行且 fail-closed。请求耗时与请求规模这类事件里没有的信息,由 Runner 在
模型调用前后单独补两条。库默认不配 handler,server 用 `--log-level` / `MAINSPRING_LOG_LEVEL`
开启;详见 [日志与排查](../guides/observability.md)。

## 用量与成本

`Usage` 五字段在每层如实累加;`mainspring-otel` 的 `CostTracker` 按价格表(csv)把 token
折成美元,未收录模型进 `unpriced` 而不是静默算 0。

```python
from mainspring_otel import CostTracker, FanoutSink, otlp_sink

sink = FanoutSink([ConsoleSink(), CostTracker()])
```

## 测试替身:零网络的 CI

`core/testing.py` 提供 `RecordingModel` / `ReplayModel` / `RecordingFixture` / `block_network`:

```python
from mainspring.testing import ReplayModel, block_network

with block_network():                      # 任何外部域名/IP 直连一律 NetworkBlocked
    model = ReplayModel(load_fixture(path)) # 逐请求回放录制结果
```

录制文件以请求摘要为键,同一份夹具可在 CI 无限次回放。框架自己的 CI 就是这样跑的:
全程零外部 API、零网络,同时覆盖工具调用与流式路径。
