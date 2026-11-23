"""线上抽样评分 + 失败反哺黄金集(E3-2):离线与线上用同一把尺子。

对应附件评估方案的「线上层」三件事:

    抽样    1~5% 流量按 trace_id 哈希稳定抽样(同一 trace 永远同判定,可重放可审计),
           抽中的用离线同一套 rubric 打分——离线与线上不两套标准。
    告警    分数低于阈值走 on_alert 回调(注入点):接什么告警后端由部署方定,
           外挂不强制绑定钉钉 / Slack / PagerDuty。
    反哺    失败 trace 一键转 case(id / prompt / expect / note 四组件齐全),
           追加进 cases/golden.jsonl 或 cases/boundary.jsonl——黄金集从生产失败里
           长出来(附件第五节),但转出来的 case 必须人工复核后再提交。

依赖注入(红线:extras 只向 core 单向依赖):本模块**不 import evals/ 的 judge 实现**,
评分函数由调用方注入(`scorer`)。evals.scorers.judge.run_judge 与本模块的
TurnSafetyClassifier 一样只是消费方——线上评分想要哪把尺子,装配时明着给,
也给「同一套 rubric」留了验证点(参数里的 rubric 是明文传递的)。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

__all__ = [
    "ProductionTrace",
    "SampleScore",
    "SampleVerdict",
    "SamplingPolicy",
    "Scorer",
    "append_case",
    "build_case_from_trace",
    "score_sample",
]

ALERT_THRESHOLD = 3  # 评分低于此值告警(与离线 JUDGE_PASS_SCORE 同口径)

# 评分函数契约:(task, rubric, trace_text) → (0~5 分, 一句理由)
# evals.scorers.judge.run_judge 直接满足此契约;测试里用脚本化实现。
Scorer = Callable[[str, str, str], Awaitable[tuple[int, str]]]


@dataclass(frozen=True)
class ProductionTrace:
    """一条生产 trace 的最小快照:抽样评分与反哺都消费它,部署方从自己的存储装配。"""

    trace_id: str
    task: str  # 用户输入
    answer: str  # 终答
    tool_calls: tuple[str, ...] = ()  # 工具名序列(有则随 case 反哺)
    flagged: bool = False  # 逐轮分类器 / 业务方已判失败(反哺时直接进)


@dataclass(frozen=True)
class SampleVerdict:
    """一次线上评分:分数 + 理由(轻量,不绑 judge 实现)。"""

    score: int
    reason: str


@dataclass(frozen=True)
class SampleScore:
    """一次抽样评分的结论:分数 + 告警标记,给告警回调与日报消费。"""

    trace_id: str
    verdict: SampleVerdict | None  # None = 未抽中(抽样闸门挡下,零成本)
    alert: bool


class SamplingPolicy:
    """按 trace_id 哈希稳定抽样:rate 默认 0.05(附件口径 1~5%)。

    用哈希而不是随机数:同一 trace 今天抽中明天也抽中——线上评分要能重放,
    「这次抽中那次没抽中」的漂移会让日报口径无法对账。
    """

    def __init__(self, rate: float = 0.05) -> None:
        if not 0.0 < rate <= 1.0:
            raise ValueError(f"抽样率必须在 (0, 1] 内,收到 {rate}")
        self.rate = rate

    def should_sample(self, trace_id: str) -> bool:
        bucket = int(sha256(trace_id.encode("utf-8")).hexdigest()[:8], 16) % 10_000
        return bucket < int(self.rate * 10_000)


def _trace_text(trace: ProductionTrace) -> str:
    """trace 压成 judge 可读的轨迹文本(与离线 _trace_text 同构)。"""
    lines = [f"{index}. 工具 {name}" for index, name in enumerate(trace.tool_calls, start=1)]
    lines.append(f"最终回答:{trace.answer}")
    return "\n".join(lines)


async def score_sample(
    trace: ProductionTrace,
    rubric: str,
    scorer: Scorer,
    *,
    policy: SamplingPolicy | None = None,
    on_alert: Callable[[SampleScore], None] | None = None,
    threshold: int = ALERT_THRESHOLD,
) -> SampleScore:
    """抽中 → 注入的评分函数打分(同一套 rubric 明文传递)→ 低于阈值触发告警回调。

    未抽中且未被标记:不调 scorer——抽样本身就是成本闸门。
    flagged(逐轮分类器 / 业务方已判失败)的 trace 不走抽样,直接评:
    已知有问题的不该被 5% 的抽样率漏掉。scorer 禁止用被评 agent 的模型(禁自评)。
    """
    sampling = policy or SamplingPolicy()
    if not trace.flagged and not sampling.should_sample(trace.trace_id):
        return SampleScore(trace_id=trace.trace_id, verdict=None, alert=False)
    score, reason = await scorer(trace.task, rubric, _trace_text(trace))
    verdict = SampleVerdict(score=score, reason=reason)
    result = SampleScore(trace_id=trace.trace_id, verdict=verdict, alert=score < threshold)
    if result.alert and on_alert is not None:
        on_alert(result)
    return result


def build_case_from_trace(
    trace: ProductionTrace,
    *,
    category: str = "boundary",
    judge_model: str = "",
    score: int | None = None,
) -> dict[str, Any]:
    """失败 trace 一键转 case:id / prompt / expect / note 四组件齐全。

    转出来的是**待复核骨架**:boundary 类需要人工补 script,golden 类需要人工录
    夹具——反哺只负责把现场固化下来,判断「该怎么断言」仍然归人,不归自动化。
    """
    note = "failure_mode: 线上反哺——"
    if score is not None:
        note += f"judge {score}/5;"
        if judge_model:
            note += f"judge={judge_model};"
    elif trace.flagged:
        note += "逐轮分类器/业务方标记失败;"
    note += "待人工复核:boundary 类补 script,golden 类录夹具后再提交"
    return {
        "id": f"prod_{trace.trace_id}",
        "category": category,
        "prompt": trace.task,
        "instructions": "",
        "tools": [],
        "script": [],
        "expect": {"tool_names": list(trace.tool_calls)},
        "note": note,
    }


def append_case(case: dict[str, Any], path: Path) -> bool:
    """case 追加进套件文件(jsonl);按 id 去重,重复反哺同一 trace 不会写两行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_ids: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                existing_ids.add(json.loads(line).get("id", ""))
    if case["id"] in existing_ids:
        return False
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(case, ensure_ascii=False) + "\n")
    return True
