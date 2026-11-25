"""Langfuse dataset 实验(E3-4 实操第 2 步):真机跑评测集,分数进面板对比。

与离线 gate 的分工:门禁判定永远在 evals.gate(回放);本脚本是实验层——
换模型 / 换 prompt 后想知道真实效果,跑一轮,Langfuse 收结果并做运行间对比。
task 复用 evals.harness.run_case(含确定性 → 端态 → judge 全套口径),
evaluator 只做口径搬运(evals.langfuse_bridge),Langfuse 侧不另发明评分标准。

用法(需本地 Langfuse v4 栈 + SDK + 可用模型):

    uv run python examples/langfuse_dataset_experiment.py \
        --provider ollama --model qwen3:14b \
        --judge-provider ollama --judge-model qwen3.5:9b

环境变量:LANGFUSE_BASE_URL / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY。
注意:dataset item 的 expected_output 是期望不是答案,task 真调模型,
judge 真调模型——实验一轮的成本与 live 评测一致,CI 禁网不跑本脚本。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.harness import run_case, validate_judge_config
from evals.langfuse_bridge import (
    DATASET_NAME,
    dataset_item_to_case,
    evaluations_from_result_dict,
)


def _connect() -> Any:
    try:
        from langfuse import Langfuse
    except ImportError as exc:
        raise SystemExit(
            "Langfuse SDK 未安装:"
            "uv add 'mainspring-langfuse[sdk]'(或 uv pip install 'langfuse>=4,<6')"
        ) from exc
    return Langfuse(
        public_key=os.getenv("LANGFUSE_PUBLIC_KEY", "pk-lf-local-mainspring"),
        secret_key=os.getenv("LANGFUSE_SECRET_KEY", "sk-lf-local-mainspring"),
        host=os.getenv("LANGFUSE_BASE_URL", "http://127.0.0.1:3001"),
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", default="ollama")
    parser.add_argument("--model", default="qwen3:14b")
    parser.add_argument("--judge-provider", default="ollama")
    parser.add_argument("--judge-model", default="qwen3.5:9b")
    parser.add_argument("--dataset-name", default=DATASET_NAME)
    parser.add_argument("--run-name", default=None, help="实验名;默认按模型生成")
    args = parser.parse_args()

    client = _connect()
    dataset = client.get_dataset(args.dataset_name)
    items = list(dataset.items)
    if not items:
        print(f"dataset '{args.dataset_name}' 为空:先跑 scripts/sync_langfuse_dataset.py")
        return 2
    print(
        f"实验:{len(items)} 条 item,"
        f"task={args.provider}/{args.model},judge={args.judge_provider}/{args.judge_model}"
    )

    # 禁自评与离线套件同一道门:judge 必须显式配置且不得等于业务模型
    cases = [dataset_item_to_case(item) for item in items]
    try:
        validate_judge_config(
            cases,
            provider=args.provider,
            model=args.model,
            judge_provider=args.judge_provider,
            judge_model=args.judge_model,
        )
    except ValueError as exc:
        print(f"judge 配置不合规:{exc}")
        return 2

    async def task(*, item: Any, **kwargs: Any) -> dict[str, Any]:
        """task 复用离线 harness 的完整执行与评分路径,输出只带结果摘要。"""
        case = dataset_item_to_case(item)
        result, _ = await run_case(
            case,
            mode="live",
            provider=args.provider,
            model=args.model,
            judge_provider=args.judge_provider,
            judge_model=args.judge_model,
        )
        return {"result": result.to_dict()}

    def item_evaluator(
        *, input: Any, output: Any, expected_output: Any, metadata: Any, **kwargs: Any
    ) -> list[dict[str, Any]]:
        """item 级 evaluator:口径搬运,不重新发明标准。"""
        result = (output or {}).get("result") or {}
        return evaluations_from_result_dict(result)

    def pass_rate_evaluator(*, item_results: list[Any], **kwargs: Any) -> dict[str, Any]:
        # SDK 把 evaluator 返回值包成 Evaluation 对象,属性访问而非下标
        scores = [
            evaluation.value
            for item in item_results
            for evaluation in (item.evaluations or [])
            if evaluation.name == "deterministic_pass"
        ]
        rate = sum(scores) / len(scores) if scores else 0.0
        return {
            "name": "run_pass_rate",
            "value": rate,
            "comment": f"{sum(scores)}/{len(scores)} 条确定性通过",
        }

    def avg_cost_evaluator(*, item_results: list[Any], **kwargs: Any) -> dict[str, Any]:
        costs = [
            evaluation.value
            for item in item_results
            for evaluation in (item.evaluations or [])
            if evaluation.name == "cost_tokens"
        ]
        avg = sum(costs) / len(costs) if costs else 0.0
        return {
            "name": "run_avg_cost_tokens",
            "value": avg,
            "comment": f"平均 {avg:.0f} tokens/条",
        }

    result = client.run_experiment(
        name=args.run_name or f"baseline-{args.model.replace(':', '-')}",
        description="mainspring 评测集真机实验(与 evals.gate 同口径)",
        data=items,
        task=task,
        evaluators=[item_evaluator],
        run_evaluators=[pass_rate_evaluator, avg_cost_evaluator],
        max_concurrency=1,  # 本地 Ollama 串行更稳,避免多请求争抢上下文窗口
    )
    print("\n实验完成:")
    print(f"  experiment_id: {result.experiment_id}")
    print(f"  面板: 项目 → Datasets → {args.dataset_name} → Experiments 对比历轮")
    for item_result in result.item_results:
        r = (item_result.output or {}).get("result") or {}
        verdict = "过" if r.get("passed") else "挂"
        judge_score = r.get("judge") and r["judge"]["score"]
        print(f"  {item_result.item.id}: {verdict} judge={judge_score}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
