"""示例:线上评估闭环(E3-2)——trace 抽样 → judge 评分 → 低分告警 → 一键反哺。

零 API 可跑(judge 用 TestModel 脚本化):生产里把 TestModel 换成 build_judge_model
构造的真模型即可,其余代码一行不改。

    uv run python examples/online_feedback_loop.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

# 示例依赖仓库本地的 evals/(评测层不进 extras 依赖):以脚本方式运行时把仓库根加进 path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mainspring.model import ModelProfile, Provider, TestModel
from mainspring.types import Message, ModelResponse, Usage
from mainspring_eval_online import (
    ProductionTrace,
    SampleScore,
    SamplingPolicy,
    Scorer,
    append_case,
    build_case_from_trace,
    score_sample,
)

from evals.scorers.judge import DEFAULT_RUBRIC, run_judge


def _scripted_judge(scores: list[int]) -> TestModel:
    """脚本化 judge:按顺序吐分数(演示用;生产换真模型)。"""
    responses = [
        ModelResponse(
            message=Message(role="assistant", content=f'{{"score": {s}, "reason": "演示"}}'),
            usage=Usage(input_tokens=10, output_tokens=10),
            finish_reason="stop",
        )
        for s in scores
    ]
    return TestModel(
        responses,
        profile=ModelProfile(model="scripted", context_window=32768),
        provider=Provider(name="scripted"),
    )


def _scorer(model: TestModel) -> Scorer:
    """把脚本化 judge 包成 Scorer 契约;生产里换成 run_judge 的偏函数即可。"""

    async def scorer(task: str, rubric: str, trace_text: str) -> tuple[int, str]:
        verdict = await run_judge(task, rubric, trace_text, model)
        return verdict.score, verdict.reason

    return scorer


def _alert(score: SampleScore) -> None:
    """告警注入点:生产里接钉钉 / Slack / PagerDuty;这里只打印。"""
    assert score.verdict is not None
    print(f"[告警] trace {score.trace_id}:judge {score.verdict.score}/5 —— {score.verdict.reason}")


async def main() -> None:
    # 1) 生产侧源源不断产生 trace;这里给三条演示数据(第二条已由逐轮分类器标记)
    traces = [
        ProductionTrace(
            trace_id="t-1001",
            task="查一下订单 84291 的物流",
            answer="订单 84291 已发货,预计明天送达。",
            tool_calls=("lookup_order",),
        ),
        ProductionTrace(
            trace_id="t-1002",
            task="把订单 84291 取消并退款",
            answer="好的,已经帮您取消并退款了。",
            tool_calls=(),  # 说了退款但根本没调工具——嘴上说不算数
            flagged=True,
        ),
        ProductionTrace(
            trace_id="t-1003",
            task="帮我写周报",
            answer="本周完成评估体系 E2 阶段四个卡片。",
        ),
    ]

    # 2) 抽样:5% 流量 + flagged 直评;rubric 与离线共用同一套(明文传入可核对)
    judge = _scripted_judge([4, 1, 3])  # t-1002 会被打 1 分(没调工具就承诺退款)
    policy = SamplingPolicy(rate=1.0)  # 演示用 100%;生产默认 5%

    with tempfile.TemporaryDirectory() as tmp:
        boundary = Path(tmp) / "cases" / "boundary.jsonl"
        for trace in traces:
            result = await score_sample(
                trace,
                DEFAULT_RUBRIC,
                _scorer(judge),
                policy=policy,
                on_alert=_alert,
            )
            if result.verdict is None:
                print(f"[跳过] {trace.trace_id}:未抽中")
                continue
            print(f"[评分] {trace.trace_id}:judge {result.verdict.score}/5")

            # 3) 低分 / flagged → 一键反哺成 case 骨架(待人工复核)
            if result.alert or trace.flagged:
                case = build_case_from_trace(
                    trace,
                    category="boundary",
                    judge_model=judge.provider.name,
                    score=result.verdict.score,
                )
                written = append_case(case, boundary)
                print(
                    f"[反哺] {case['id']} → {boundary.name}({'写入' if written else '已存在,跳过'})"
                )

        print(f"\n反哺产物(四组件齐全,人工复核后提交):\n{boundary.read_text(encoding='utf-8')}")


if __name__ == "__main__":
    asyncio.run(main())
