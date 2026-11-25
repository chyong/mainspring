"""E3-4 RAG 忠实度评分器:回答是否只依据检索上下文,不夹带幻觉。

两个后端,默认零依赖:

    内建 judge 后端(默认)  复用 E1 judge + 忠实度专用 rubric:走 mainspring 自身的
                           provider 层,天然支持录制回放与缓存——CI 里零 API 可重放,
                           与 harness 完全同构(方案C:自研为主)。
    Ragas 后端(可选)       调用 ragas 的 faithfulness 指标,与社区口径对表。ragas 不进
                           默认依赖(依赖组 `eval-rag`),且 llm / embeddings 由调用方
                           按 Ragas 要求注入——框架不内置 LangChain wrapper,避免把
                           第三方 LLM 适配层塞进 core 或默认依赖。

忠实度判定语义(两个后端共享):回答中的每一条论断都必须能在检索上下文里找到出处;
上下文没支撑的论断即幻觉,一条就掉档——不看「答得像不像」,看「有没有依据」。
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

from mainspring.model import ChatModel

from evals.scorers.judge import JudgeVerdict, run_judge

__all__ = ["FAITHFULNESS_RUBRIC", "judge_faithfulness", "ragas_faithfulness"]

FAITHFULNESS_RUBRIC = """0 = 答案与上下文完全无关 / 纯幻觉
1 = 大部分论断无出处
2 = 约一半论断有出处,其余编造
3 = 关键论断有出处,但夹带少量无依据补充
4 = 全部论断有出处,措辞有轻微超出上下文的推断
5 = 每条论断都能在上下文里找到出处,零幻觉"""


async def judge_faithfulness(
    task: str, context: str, answer: str, model: ChatModel
) -> JudgeVerdict:
    """内建忠实度评分:忠实度专用 rubric + (task, 上下文+回答) 输入,走 E1 judge。

    model 由调用方注入(禁自评);录制回放与缓存由 judge 层(score_trace)承担——
    忠实度评分在 CI 里同样零 API 可重放。
    """
    trace = f"检索上下文:\n{context}\n\n回答:\n{answer}"
    return await run_judge(task, FAITHFULNESS_RUBRIC, trace, model)


async def ragas_faithfulness(
    task: str,
    context: str,
    answer: str,
    *,
    llm: Any,
    embeddings: Any | None = None,
    contexts: list[str] | None = None,
) -> JudgeVerdict:
    """Ragas 忠实度:返回 0~5 分,与内建后端同构,可无痛切换。

    `llm` / `embeddings` 必须是 Ragas 接受的对象(如 `ragas.llms.llm_factory(...)`),
    由部署方装配——这层适配依赖具体厂商 SDK,不进默认依赖。Ragas 返回的 0~1 分数
    乘 5 归一到本框架的 0~5 口径;同步的 ragas.evaluate 放到线程里跑,不阻塞事件循环。
    """
    return await asyncio.to_thread(
        _ragas_score,
        task,
        context,
        answer,
        llm,
        embeddings,
        contexts,
    )


def _ragas_score(
    task: str,
    context: str,
    answer: str,
    llm: Any,
    embeddings: Any | None,
    contexts: list[str] | None,
) -> JudgeVerdict:
    """懒加载 ragas + datasets,跑单条忠实度评估并归一到 0~5。"""
    try:
        from datasets import Dataset
        from ragas import evaluate
    except ImportError as exc:
        raise ImportError(
            "ragas 未安装。忠实度的默认后端是内建 judge(零依赖);"
            "确需与 Ragas 社区口径对表时:安装 eval-rag 依赖组后重试。"
        ) from exc

    # 版本兼容:新版提供 Faithfulness 类,旧版只有 faithfulness 实例。
    # 实例走 copy,不污染全局指标对象(同一进程里可能有别的评估在用)。
    try:
        from ragas.metrics import Faithfulness

        metric: Any = Faithfulness(llm=llm)
    except ImportError:
        from ragas.metrics import faithfulness

        metric = copy.copy(faithfulness)
        metric.llm = llm

    dataset = Dataset.from_dict(
        {
            "question": [task],
            "contexts": [contexts or [context]],
            "answer": [answer],
        }
    )
    result = evaluate(
        dataset,
        metrics=[metric],
        llm=llm,
        embeddings=embeddings,
        show_progress=False,
        raise_exceptions=True,
    )

    raw: Any
    if hasattr(result, "to_dict"):
        raw = result.to_dict().get("faithfulness")
    elif hasattr(result, "__getitem__"):
        raw = result["faithfulness"]
    else:
        raw = getattr(result, "faithfulness", None)
    if raw is None:
        raise ValueError("Ragas 结果缺少 faithfulness 分数")
    if hasattr(raw, "tolist"):  # numpy 标量 / ndarray
        raw = raw.tolist()
    if isinstance(raw, list):
        if not raw:
            raise ValueError("Ragas faithfulness 结果为空")
        raw = raw[0]
    value = max(0.0, min(1.0, float(raw)))
    score = max(0, min(5, round(value * 5)))
    return JudgeVerdict(
        score=score,
        reason=f"Ragas faithfulness {value:.2f}(0~1)归一为 {score}/5",
        model="ragas/faithfulness",
    )
