# mainspring-langfuse:trace 面板外挂(E3-3,可选依赖)

## 什么时候才需要它(先读这张表再装)

| 现状 | 建议 |
|---|---|
| 只有工程师跑评估、看报告 | **不要装**。报告(run_eval 输出)+ 快照 + 夹具回放已经覆盖判定、门禁、回归对比 |
| PM / QA 要看「agent 到底做了什么」的面板 | 装。自托管 Langfuse,trace 自动入库,数据不出网 |
| 跨团队协作查线上现场 | 装。trace 按 session_id(run_id)串树,分享链接即可协作 |

装上它**不会**让评估变准:judge、门禁、端态预言机全部在离线 harness 里;
面板只是「看现场」的锦上添花。

## 装法与跑法

```bash
# SDK 永不进默认依赖(CI 禁网不装,卸载后核心套件全绿)
uv add "mainspring-langfuse[sdk]"

# compose 起自托管 Langfuse(host 默认 http://127.0.0.1:3000)
# 密钥从环境变量 / 构造参数传,不进代码库
```

```python
from mainspring_langfuse import langfuse_sink
from mainspring import Runner

runner = Runner(sink=langfuse_sink(host="http://127.0.0.1:3000"))
# 事件自动成 trace/span 树:run → chat / tool / guardrail,与 otel 外挂同一张事件面
```

## 设计

- **client 注入**:`LangfuseSink` 只依赖三方法客户面(start_trace / start_span / end),
  SDK 适配器懒加载——CI 不装 SDK 照常全绿,映射逻辑用 Fake client 回归;
- **先脱敏再上面板**:payload 过 core `redact_payload`,密钥 / SecretStr 不进 metadata;
- **树不断**:审批恢复等首个事件缺 run_started 的场景自动补根 trace;
- SDK 版本兼容面收敛在 `_SdkAdapter` 一个类(langfuse>=3,部署时按版本核对方法名)。
