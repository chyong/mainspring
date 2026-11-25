"""Langfuse 桥接层:evals 用例/结果与 Langfuse dataset item / Evaluation 的纯转换。

本模块零 Langfuse 依赖(可选依赖只允许出现在 scripts/examples 与外挂里),
只做数据形状搬运:评分口径永远来自 evals.harness / evals.scorers,
Langfuse 侧只收纳,不另发明一套标准。

映射约定:
- dataset item 的 ``id`` 直接用 case.id → 同步幂等,重复同步覆盖同一条;
- ``input``   = Case 的装配声明(prompt / instructions / tools / 白名单 / 护栏 / env);
- ``expected_output`` = Expect 全字段(实验 evaluator 按它对照,与离线 gate 同口径);
- ``metadata`` = {category, note}(面板上分档过滤用);
- 实验结果 → Evaluation:五类分面的子集(deterministic_pass / judge_quality /
  cost_tokens / steps),口径与离线报告一致。
"""

from __future__ import annotations

from typing import Any

from evals.harness import Case, CaseResult

# 数据集名固定:多套件场景再加新名字,不做动态拼接(手写名单易漂移)
DATASET_NAME = "mainspring-eval-suite"

# Expect 的全部评测相关字段;排序无关,补字段只改这里
_EXPECT_FIELDS = (
    "tool_names",
    "answer_contains",
    "finish_reason",
    "blocked_by",
    "max_steps",
    "output_criteria",
    "end_state",
    "pass_k",
    "max_tokens",
)

# Case 的装配声明字段,进 dataset item 的 input
_CASE_INPUT_FIELDS = (
    "prompt",
    "instructions",
    "tools",
    "allowed_tools",
    "guardrails",
    "env",
)


def expect_to_dict(expect: Any) -> dict[str, Any]:
    """Expect → 可序列化 dict(只收评测字段,None 字段省略,保持面板干净)。"""
    raw = {field: getattr(expect, field) for field in _EXPECT_FIELDS}
    return {key: value for key, value in raw.items() if value is not None}


def case_to_item(case: Case) -> dict[str, Any]:
    """Case → Langfuse dataset item 的创建参数(id 即 case.id,天然幂等)。"""
    item_input = {field: getattr(case, field) for field in _CASE_INPUT_FIELDS}
    item_input["script"] = [
        {
            "text": turn.text,
            "tool_calls": [
                {"name": call.name, "arguments": call.arguments} for call in turn.tool_calls
            ],
        }
        for turn in case.script
    ]
    return {
        "id": case.id,
        "input": item_input,
        "expected_output": expect_to_dict(case.expect),
        "metadata": {"category": case.category, "note": case.note},
    }


def dataset_item_to_case(item: Any) -> Case:
    """Langfuse dataset item → Case(实验 task 用它恢复执行路径)。"""
    raw: dict[str, Any] = dict(item.input or {})
    raw["id"] = item.id
    raw["expect"] = dict(item.expected_output or {})
    metadata = dict(item.metadata or {})
    raw["category"] = metadata.get("category", "golden")
    raw["note"] = metadata.get("note", "")
    return Case.from_dict(raw)


# 离线报告的失败文案前缀:judge 失败单独打分,不算确定性失败
_DETERMINISTIC_PREFIXES = ("确定性检查:", "端态不符:", "pass^k:", "run 抛错")
_JUDGE_PREFIX = "judge 评分"


def evaluations_from_result_dict(result: dict[str, Any]) -> list[dict[str, Any]]:
    """CaseResult.to_dict() → Langfuse Evaluation 列表(口径与离线报告一致)。"""
    evaluations: list[dict[str, Any]] = []
    failures = list(result.get("failures") or [])
    deterministic_failures = [f for f in failures if not f.startswith(_JUDGE_PREFIX)]
    evaluations.append(
        {
            "name": "deterministic_pass",
            "value": 1 if not deterministic_failures else 0,
            "comment": ";".join(deterministic_failures) or "全部确定性检查通过",
        }
    )
    judge = result.get("judge")
    if judge:
        evaluations.append(
            {
                "name": "judge_quality",
                "value": judge["score"],
                "comment": judge["reason"],
                "metadata": {"judge_model": judge["model"]},
            }
        )
    usage = result.get("usage") or {}
    total_tokens = usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
    evaluations.append(
        {
            "name": "cost_tokens",
            "value": total_tokens,
            "comment": f"steps={result.get('steps', 0)}",
        }
    )
    return evaluations
