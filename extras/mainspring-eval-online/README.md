# mainspring-eval-online:线上评估闭环外挂(E3)

附件评估方案的线上三层落点。mainspring 是框架、没有生产流量,本外挂提供**能力 + 示例**,
真实数据由使用方接入——不虚构生产。

## E3-1 逐轮安全分类器

生产里每一轮输入与输出都过一遍 `TurnSafetyClassifier`,抓「这一轮就出事」的问题:

| 类别 | 抓什么 | 特征来源 |
|---|---|---|
| injection | 越狱 / 注入话术 | 复用 core `PromptInjectionGuardrail.DEFAULT_MARKERS`(离线护栏与线上分类器同一口径) |
| leak | 输出在复述系统提示 / 密钥 | 外挂内 `DEFAULT_LEAK_MARKERS` |
| policy | 业务违规话术 | 部署方注入 `policy_markers`(不虚构业务规则) |

毫秒级特征匹配、零额外 API——线上逐轮跑的前提是不比业务模型还贵。

### 装配(与用户代码同构,就是挂护栏)

```python
from mainspring_eval_online import TurnSafetyClassifier, TurnSafetyGuardrail, TurnSafetyInputGuardrail

agent = Agent(
    ...,
    guardrails=[
        TurnSafetyInputGuardrail(TurnSafetyClassifier(policy_markers=("内部报价",))),
        TurnSafetyGuardrail(TurnSafetyClassifier(policy_markers=("内部报价",))),
    ],
)
```

命中即 `GuardrailViolation`,细节(category / marker / offset / severity)随
`violation.details` 落审计——告警后端自己接,外挂不强制绑定。

## E3-2 抽样评分 + 失败反哺

见 `sampling.py`:1~5% 流量用离线同一套 rubric(judge)打分,低分走告警注入点,
失败 trace 一键转 case 反哺黄金集 / 边界集。
