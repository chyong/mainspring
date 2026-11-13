# 日志与排查(T21)

后端此前几乎无日志可看:模型交互、工具调用、Hook、护栏这些节点内核**早有结构化事件**,
但事件只流向 `TracingSink`(前端 SSE、ConsoleSink JSONL、OTel),从没进过 Python logging。
T21 补的是运维日志面,不改变事件面。

## 两套观测面,别混用

| | `RunEvent` / `TracingSink` | Python logging(T21) |
|---|---|---|
| 定位 | **唯一事实源**:审计、成本、span 树、回放、前端卡片 | 运维排障:人读、可 grep、按级别开关 |
| 关联键 | `run_id` / `parent_run_id` / `step_id` / `seq` | 日志行前缀 `[run=… step=…]` + `seq` |
| 内容 | 完整 payload(先脱敏),含 usage、裁决、diff 预览 | 只投影结构化元数据,**不含正文** |
| 出口 | `sink.emit`,由 yaml / 装配层决定 | `mainspring` 命名空间,默认 stderr |
| 契约 | `RunEvent.type` 是 Literal 定稿,**不许为日志新增类型** | 只读投影,不写回事件 |

两者在 `_EventEmitter.emit` 单点相接:日志写在 `sink.emit` **之前**,所以即使自定义 sink 挂了,
运行痕迹仍在。事件面与 AG-UI wire 一字段未改。

## 打开日志

server 默认就是 INFO,输出到 stderr,不额外配置:

```bash
python -m mainspring_server --log-level INFO
# 或
MAINSPRING_LOG_LEVEL=DEBUG python -m mainspring_server
```

| 参数 | 取值 | 说明 |
|---|---|---|
| `--log-level` | `DEBUG` / `INFO` / `WARNING` / `ERROR` | 只作用于 `mainspring` 命名空间 |
| `MAINSPRING_LOG_LEVEL` | 同上 | CLI 未指定时生效 |

库侧(自己写脚本 / 嵌入其它进程)按标准库纪律**默认不装 handler**,只传播到宿主 root,
因此未配置时只会看到 WARNING 以上。需要独立格式时显式开启:

```python
from mainspring.logconf import configure_logging

configure_logging("INFO")  # 幂等:重复调用不叠加 handler,不动 root / uvicorn
```

`configure_logging` 设 `mainspring.propagate = False`,避免同一行被宿主 root handler 打第二遍。
若宿主已有自己的日志平台,不要调它,直接给 `mainspring` logger 挂自己的 handler 即可。

## 一条 run 的日志长什么样

格式 `时间 级别 logger | [run=… step=…] 事件类型 seq=… 字段…`。下面是真机实跑
(`TestModel` + 输出护栏 / 工具 Hook / 模型异常三个场景)的节选,`run_id` 做了省略:

```text
2026-11-13 16:00:20,032 INFO  mainspring.events | [run=run_6ed… step=0] run_started seq=0 agent_name=demo-guard
2026-11-13 16:00:20,032 INFO  mainspring.runner | [run=run_6ed… step=1] 模型请求开始 model=test-model messages=2 tools=0 streaming=False
2026-11-13 16:00:20,032 INFO  mainspring.events | [run=run_6ed… step=1] llm_call seq=0 model=test-model usage={'input_tokens': 11, 'output_tokens': 4, ...} attempts=1 finish_reason=stop
2026-11-13 16:00:20,032 INFO  mainspring.runner | [run=run_6ed… step=1] 模型请求完成 model=test-model attempts=1 finish=stop elapsed=0.00s
2026-11-13 16:00:20,032 WARNING mainspring.events | [run=run_6ed… step=1] guardrail seq=1 guardrail_name=demo-output-guard verdict=deny phase=output reason=演示:输出命中规则
2026-11-13 16:00:20,034 INFO  mainspring.events | [run=run_6ed… step=1] run_finished seq=2 finish_reason=guardrail

2026-11-13 16:00:20,034 WARNING mainspring.events | [run=run_f97… step=1] hook seq=1 hook_name=demo-write-guard verdict=deny reason=演示:写操作需要人审 call_id=c1
2026-11-13 16:00:20,034 INFO  mainspring.events | [run=run_f97… step=1] tool_call seq=2 call_id=c1 name=write_file result=(is_error=True,untrusted=False,content_len=45)
2026-11-13 16:00:20,034 WARNING mainspring.runner | [run=run_7f2… step=1] 模型请求失败 model=test-model error=ModelAPIError elapsed=0.00s
2026-11-13 16:00:20,034 ERROR mainspring.events | [run=run_7f2… step=1] run_failed seq=0 exception_type=ModelAPIError message_redacted=上游 429
```

排查时 `grep 'run=<id>'` 就能串起整条链。工具结果再长也只报 `content_len`,不会把文件正文
刷进日志。Windows 终端若中文乱码,给进程加 `PYTHONIOENCODING=utf-8`。

## 排查手册

| 现象 | 先看哪条 | 判断 |
|---|---|---|
| 请求卡住 / 很慢 | `模型请求开始` 有没有 `模型请求完成`,`elapsed=` 多少 | 只有开始 = 卡在 provider;完成但很慢 = 看 `attempts`(重试)与 `model_fallback` |
| 模型报错 | `模型请求失败` + `run_failed`(ERROR) | `error=` 是异常类型,`exception_type=` / `message_redacted=` 给归因 |
| 工具没执行 / 被拒 | `hook` 行 `verdict=deny` 或 `require_approval` | WARNING 级;`hook_name` 指出是哪个策略,`reason` 给出理由 |
| 输出被拦 | `guardrail` 行(WARNING) | `guardrail_name` / `phase=input\|output` / `reason` |
| 换了模型 | `model_fallback` 行(WARNING) | `from_model` → `to_model`、`error_type`、`reason=cooldown` 等 |
| 审批卡片不出现 / 不更新 | `审批事件缺 call_id`、`审批裁决未登记`(WARNING) | apps 层静默分支已留痕;另有 `审批记录复核后投影为 expired` 解释卡片为何变灰 |
| Hook / 护栏「明明没配却生效」 | `hook 执行失败` / `post hook 失败` / `护栏执行失败`(WARNING) | 策略自身抛异常按 deny,以前完全静默 |
| 计数 / 压缩行为突变 | `tiktoken 不可用,token 计数降级为字符估算` | 估算误差会改变预算与压缩时机,不是无害降级 |
| run 异常收尾 | `运行任务异常结束(可能无终态事件)`(WARNING) | SSE 侧可能看不到终态,日志是唯一线索 |

## 级别表

| 级别 | 内容 |
|---|---|
| ERROR | `run_failed` |
| WARNING | `model_fallback`、`guardrail`、非 allow 的 `hook`、`approval_pending`;以及所有「静默分支」告警(模型请求失败、Hook/护栏崩溃、审批登记失败、计数器降级) |
| INFO | `run_started` / `run_finished`、`llm_call`、`tool_call`、allow 的 `hook`、`approval_resolved`、`context_compact`、模型请求开始/完成、HTTP 侧 run 与审批裁决 |
| DEBUG | apps 层正常态跳过(展示记录未装配、单轮无会话) |
| **不打** | `llm_delta`(逐 token,成千上万条)、payload 里的未知键 |

## 边界与红线

- **零泄密**:日志只按 `_SAFE_FIELDS` 白名单放行(默认不打印,未知键 fail-closed),
  再过一次 `redact_payload`。prompt 正文、历史消息、工具参数、工具结果正文、图像 base64、
  逐 token delta 一律不进日志。`tool_call` 的 `result` 只投影 `is_error` / `untrusted` /
  `content_len`。需要原文请去看事件 / 会话存储,别放宽日志。
- **零新依赖、零新事件类型**:只用 stdlib `logging`;事件面 T1-7 已定稿,日志是只读投影。
- **热路径零开销**:`log_event` 先判级别再格式化,`llm_delta` 与级别不足时零字符串构造。
  日志是同步 I/O,不要把它接到逐 token 事件上。
- **未覆盖**:sandbox worker 子进程内的 rlimit 静默跳过、MCP 工具白名单过滤、provider 方言
  内部的 SSE 空帧跳过,仍留在各自外挂/方言内,本次不动,避免把 apps 与 extras 全量卷进来。
  它们失败时上游的 `tool_call` / `run_failed` 日志仍会留痕。
