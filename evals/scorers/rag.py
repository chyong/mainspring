"""E3-4 RAG 忠实度评分器:回答是否只依据检索上下文,不夹带幻觉。

两个后端,默认零依赖:

    内建 judge 后端(默认)  复用 E1 judge + 忠实度专用 rubric:走 mainspring 自身的
                           provider 层,天然支持录制回放与缓存——CI 里零 API 可重放,
                           与 harness 完全同构(方案C:自研为主)。
    Ragas 后端(可选)       ragas 的 faithfulness 口径;ragas 不进默认依赖
                           (pyproject 的 eval-rag 依赖组),装了才可加载,卸载后
                           其余套件全绿。仅当业务 agent 的 RAG 占比高、需要与
                           社区口径对表时再启用;LLM wrapper 适配属部署期工作。

忠实度判定语义(两个后端共享):回答中的每一条论断都必须能在检索上下文里找到出处;
上下文没支撑的论断即幻觉,一条就掉档——不看「答得像不像」,看「有没有依据」。
"""

from __future__ import annotations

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
    task: str, context: str, answer: str, model: ChatModel
) -> JudgeVerdict:
    """Ragas 后端:faithfulness 指标口径;懒加载,没装 ragas 给可安装提示。

    返回值对齐内建后端(JudgeVerdict),调用方可在两个后端间无痛切换——分数都是
    0~5(Ragas 返回的 0~1 乘 5 归一)。依赖组:pyproject 的 `eval-rag`。
    """
    try:
        from ragas.metrics import faithfulness  # noqa: F401 - 口径来自 ragas,此处仅做装载检查
    except ImportError as exc:
        raise ImportError(
            "ragas 未安装。忠实度的默认后端是内建 judge(零依赖);"
            "确需与 Ragas 社区口径对表时:安装 eval-rag 依赖组后重试。"
        ) from exc

    # 口径对齐入口就位,LLM wrapper 适配(mainspring ChatModel → ragas 期望接口)属部署期工作
    raise NotImplementedError(
        "Ragas 后端需要 LLM wrapper 适配;部署期实现。"
        "当前请用 judge_faithfulness(内建后端,零依赖且可录制回放)。"
    )
