"""E1-3 judge 校准工具:方差测量 + 人工一致率统计。

没有校准的 judge 分数不可信:rubric 太模糊时,同一输出今天 4 分明天 2 分——
拿这种分数做门禁,等于拿骰子卡发布。本模块落附件 3.2 的两条校准路径:

    方差    同一 (task, trace) 跑 judge 多次(默认 3 次),分差超过容差(默认 1 分)
           即告警「rubric 太模糊」——先改 rubric,再信任何数字。方差测量必须绕过
           缓存(直接 run_judge):缓存的恰恰是我们要怀疑的东西。
    一致率  人工标定 N 条真实输出 → judge 跑同一批 → 一致率低于阈值(默认 80%)
           提示收紧 rubric 重测。一致判定默认精确匹配(可放宽 tolerance)。

judge 模型标识随每次测量记录(verdict.model):provider 静默升级会神不知鬼不觉改掉
基线,校准报告里必须能查到「这批分是谁打的」。

用法(有 key 的环境):

    import asyncio
    from evals.scorers.calibrate import measure_agreement, measure_variance
    from evals.scorers.judge import build_judge_model

    model = build_judge_model("openai", "gpt-5")
    variance = asyncio.run(measure_variance(task, rubric, trace, model))
    agreement = asyncio.run(measure_agreement(samples, model))
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mainspring.model import ChatModel

from evals.scorers.judge import JudgeVerdict, run_judge

__all__ = [
    "AgreementItem",
    "AgreementReport",
    "VarianceReport",
    "measure_agreement",
    "measure_variance",
]

AMBIGUOUS_SPREAD = 1  # 分差容差:同输出多次评分分差超过 1 分即判 rubric 模糊
AGREEMENT_THRESHOLD = 0.80  # 一致率底线:低于则提示收紧 rubric 重测


@dataclass(frozen=True)
class VarianceReport:
    """方差测量结论:scores 保留原始分,结论要能直接变成行动(改 rubric)。"""

    scores: list[int]
    spread: int
    allowed_spread: int
    model: str  # judge 标识(pin 版本可查)
    reasons: list[str] = field(default_factory=list)

    @property
    def ambiguous(self) -> bool:
        return self.spread > self.allowed_spread

    def warning(self) -> str | None:
        """模糊时给出可执行的告警文案;稳定返回 None。"""
        if not self.ambiguous:
            return None
        return (
            f"rubric 太模糊:同一输出 {len(self.scores)} 次评分为 {self.scores},"
            f"分差 {self.spread} 超过容差 {self.allowed_spread}。"
            "先收紧 rubric 行为锚点再重测,不要直接信这批分数。"
        )


@dataclass(frozen=True)
class AgreementItem:
    """一条人工标定样本的对照结果。"""

    case_id: str
    human_score: int
    judge_score: int
    judge_reason: str
    model: str

    @property
    def agree(self) -> bool:
        return self.judge_score == self.human_score


@dataclass(frozen=True)
class AgreementReport:
    """一致率结论:低于阈值不是失败,是「rubric 还没校准好」的信号。"""

    items: list[AgreementItem]
    rate: float
    threshold: float

    @property
    def calibrated(self) -> bool:
        return self.rate >= self.threshold

    def advice(self) -> str | None:
        """未达标时给可执行的下一步;达标返回 None。"""
        if self.calibrated:
            return None
        disagreements = [item for item in self.items if not item.agree]
        detail = ";".join(
            f"{item.case_id}(人工 {item.human_score} / judge {item.judge_score})"
            for item in disagreements
        )
        return (
            f"judge 一致率 {self.rate:.0%} 低于阈值 {self.threshold:.0%}。"
            f"分歧点:{detail}。收紧这些 case 对应分值档的行为锚点后重测。"
        )


async def measure_variance(
    task: str,
    rubric: str,
    trace: str,
    model: ChatModel,
    *,
    runs: int = 3,
    allowed_spread: int = AMBIGUOUS_SPREAD,
) -> VarianceReport:
    """同一 (task, trace) 独立跑 judge N 次:直接调 run_judge,刻意绕过缓存。"""
    verdicts: list[JudgeVerdict] = []
    for _ in range(runs):
        verdicts.append(await run_judge(task, rubric, trace, model))
    scores = [verdict.score for verdict in verdicts]
    return VarianceReport(
        scores=scores,
        spread=max(scores) - min(scores),
        allowed_spread=allowed_spread,
        model=verdicts[0].model,
        reasons=[verdict.reason for verdict in verdicts],
    )


async def measure_agreement(
    samples: list[dict[str, Any]],
    model: ChatModel,
    *,
    threshold: float = AGREEMENT_THRESHOLD,
) -> AgreementReport:
    """人工标定样本对照 judge:每条样本含 case_id / task / trace / rubric / human_score。"""
    items: list[AgreementItem] = []
    for sample in samples:
        verdict = await run_judge(sample["task"], sample["rubric"], sample["trace"], model)
        items.append(
            AgreementItem(
                case_id=str(sample["case_id"]),
                human_score=int(sample["human_score"]),
                judge_score=verdict.score,
                judge_reason=verdict.reason,
                model=verdict.model,
            )
        )
    rate = (sum(1 for item in items if item.agree) / len(items)) if items else 0.0
    return AgreementReport(items=items, rate=rate, threshold=threshold)
