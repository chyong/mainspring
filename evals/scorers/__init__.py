"""评估体系评分器(E1 起):第二档 LLM-as-judge 与其配套工具。

分层硬顺序(方案C 定死的接口):deterministic(第一档,harness._judge)→ judge(第二档,
本模块,仅当 case 声明 output_criteria)→ 人工(第三档,不进 CI)。judge 只评
「活到第二关」的 case——便宜的确定性检查先快速失败,judge 的每次调用都是真金白银。
"""

from evals.scorers.calibrate import (
    AgreementItem,
    AgreementReport,
    VarianceReport,
    measure_agreement,
    measure_variance,
)
from evals.scorers.judge import (
    DEFAULT_RUBRIC,
    JUDGE_INSTRUCTIONS,
    RUBRIC_VERSION,
    JudgeCache,
    JudgeVerdict,
    build_judge_model,
    judge_prompt,
    parse_judge_response,
    rubric_digest,
    run_judge,
    score_trace,
)

__all__ = [
    "DEFAULT_RUBRIC",
    "JUDGE_INSTRUCTIONS",
    "RUBRIC_VERSION",
    "AgreementItem",
    "AgreementReport",
    "JudgeCache",
    "JudgeVerdict",
    "VarianceReport",
    "build_judge_model",
    "judge_prompt",
    "measure_agreement",
    "measure_variance",
    "parse_judge_response",
    "rubric_digest",
    "run_judge",
    "score_trace",
]
