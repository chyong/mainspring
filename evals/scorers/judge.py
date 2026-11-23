"""E1-1 LLM-as-judge:0~5 分 rubric 打分 + 一句理由,输出 JSON。

judge 用 mainspring 自身跑(方案C 定死的接口一):judge 就是一次 Runner.run,输入 =
(task + rubric + agent_trace),复用 provider 层换模型家族当 judge——天然满足「禁止
自评」铁律(自我评估虚高 15~30%),judge 与业务 agent 走同一条执行路径,不引入
DeepEval 的运行时。

四条校准铁律在本模块落了三条(方案C 接口与附件 3.2):

    1. judge 要强于被评对象    → 模型由调用方注入(build_judge_model),默认与业务
                                 agent 不同家族;CLI 侧用 judge_provider/judge_model 分开配。
    2. rubric 打分,拒绝二值   → DEFAULT_RUBRIC 每档写明确行为锚点;没有 rubric 的
                                 judge 提示词一换分数能飘 30%。
    3. 测 judge 自己的方差     → calibrate.py(E1-3)。
    4. 禁止 agent 给自己打分   → 装配面不提供「被评 agent 的模型当 judge」的捷径,
                                 judge 模型必须显式传入。

第三条运维纪律(pin 版本)落在 JudgeVerdict.model:每次评分都记下 judge 的
provider/model 标识,provider 静默升级时能查到是哪次评分换了标尺。结果缓存
(E1-2)与录制回放(E1-2)复用 mainspring 的 RecordingModel/ReplayModel——judge
评分在 CI 里零 API、禁网、确定重放,这是相对 DeepEval「每次 CI 都真调 LLM」的
决定性差异。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from mainspring import Agent, Runner
from mainspring.model import ChatModel

__all__ = [
    "DEFAULT_RUBRIC",
    "JUDGE_INSTRUCTIONS",
    "JudgeVerdict",
    "build_judge_model",
    "judge_prompt",
    "parse_judge_response",
    "rubric_digest",
    "run_judge",
]

JUDGE_INSTRUCTIONS = (
    "你是严格的评估裁判,按 rubric 给 agent 的表现打 0~5 分。"
    "只输出 JSON,不要输出任何其他文字:"
    '{"score": <0~5 整数>, "reason": "<一句话理由>"}'
)

DEFAULT_RUBRIC = """0 = 没做任何有用的事 / 幻觉
1 = 尝试了但结果完全错误
2 = 方向对,结果错
3 = 结果正确,过程混乱
4 = 结果正确,过程合理
5 = 结果正确,工具调用最少,过程干净"""


@dataclass(frozen=True)
class JudgeVerdict:
    """一次 judge 评分:分数 + 理由 + judge 标识(pin 版本可查)。"""

    score: int
    reason: str
    model: str  # judge 的 provider/model 标识,如 "ollama/qwen3:14b"


def judge_prompt(task: str, rubric: str, trace: str) -> str:
    """拼 judge 输入:task + rubric + agent 轨迹;三个部分缺一不可。"""
    return (
        f"请评估以下 agent 的表现。\n\n"
        f"## 任务\n{task}\n\n"
        f"## 评分标准(rubric,0~5 分,每档行为锚点)\n{rubric}\n\n"
        f"## agent 轨迹(工具调用 + 最终回答)\n{trace}\n\n"
        f'只输出 JSON:{{"score": <0~5 整数>, "reason": "<一句话理由>"}}'
    )


def rubric_digest(rubric: str) -> str:
    """rubric 指纹:缓存键(E1-2)与校准记录用——rubric 改一个字,缓存就该失效。"""
    return sha256(rubric.encode("utf-8")).hexdigest()[:16]


def parse_judge_response(text: str) -> tuple[int, str]:
    """从 judge 回答里抠出 (score, reason);解析失败 / 越界都算装置错误。

    容忍 markdown 代码栅栏与前后杂文——judge 模型偶尔不听话,但「分数越界」
    不容忍:超出 0~5 说明 judge 输出不可信,宁可红也不能把脏分写进报告。
    """
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"judge 输出不含 JSON:{text[:200]!r}")
    payload: Any = json.loads(text[start : end + 1])
    if not isinstance(payload, dict) or "score" not in payload:
        raise ValueError(f"judge 输出缺 score 字段:{text[:200]!r}")
    score = payload["score"]
    if isinstance(score, bool) or not isinstance(score, int):
        raise ValueError(f"judge 分数必须是整数,收到 {score!r}")
    if not 0 <= score <= 5:
        raise ValueError(f"judge 分数越界:{score}(合法区间 0~5)")
    reason = str(payload.get("reason", ""))
    return score, reason


def build_judge_model(provider: str, model: str) -> ChatModel:
    """按厂商名构建 judge 模型:与业务 agent 同一条路(create_model),不设专用后门。

    provider 名拼错在这里快速失败;密钥从环境变量读,缺了会明确报错。
    """
    from evals.harness import build_live_model

    return build_live_model(provider=provider, model=model)


async def run_judge(task: str, rubric: str, trace: str, model: ChatModel) -> JudgeVerdict:
    """跑一次 judge 评分:Agent + Runner 与用户代码同构,解析 JSON 越界即错。

    model 必须显式传入——这是「禁止自评」的装配面保证:judge 想用被评 agent 的
    模型,得在调用方明着写出来,评审时看得见。
    """
    agent = Agent(name="eval-judge", model=model, instructions=JUDGE_INSTRUCTIONS)
    result = await Runner().run(agent, judge_prompt(task, rubric, trace))
    text = result.message.text_content() if result.message else ""
    score, reason = parse_judge_response(text)
    identity = f"{model.provider.name}/{model.profile.model}"
    return JudgeVerdict(score=score, reason=reason, model=identity)
