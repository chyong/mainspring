"""mainspring 外挂:线上评估闭环(E3)。

部件对应附件评估方案的线上层:

    classifier  逐轮安全分类器(毫秒级特征匹配,生产逐轮跑,不做额外探针)
    guardrails  把分类器包成 Input/OutputGuardrail,挂上 Agent 即逐轮生效
    sampling    1~5% 流量同套 rubric 抽样评分 + 低分告警注入点 + 失败一键反哺

红线:只向 core 单向依赖(零反向依赖);core 零改动;不用本外挂时删除即可,框架不受影响。
"""

from mainspring_eval_online.classifier import (
    TurnFinding,
    TurnSafetyClassifier,
)
from mainspring_eval_online.guardrails import (
    TurnSafetyGuardrail,
    TurnSafetyInputGuardrail,
)
from mainspring_eval_online.sampling import (
    ProductionTrace,
    SampleScore,
    SampleVerdict,
    SamplingPolicy,
    Scorer,
    append_case,
    build_case_from_trace,
    score_sample,
)

__all__ = [
    "ProductionTrace",
    "SampleScore",
    "SampleVerdict",
    "SamplingPolicy",
    "Scorer",
    "TurnFinding",
    "TurnSafetyClassifier",
    "TurnSafetyGuardrail",
    "TurnSafetyInputGuardrail",
    "append_case",
    "build_case_from_trace",
    "score_sample",
]
