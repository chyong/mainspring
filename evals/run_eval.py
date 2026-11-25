"""T3-10 评测入口:golden 回放跑分 / 真机跑分 / 录制夹具 / 基线对比。

常用四种跑法:

    # 1) 回放:CI 与日常回归,全程零 API(夹具严格比对请求,提示漂移即红)
    #    用例声明 output_criteria 时 judge 必须显式配,且不能等于业务模型(禁自评)
    uv run python -m evals.run_eval --mode replay \
      --judge-provider ollama --judge-model qwen3.5:9b

    # 2) 真机:换模型 / 换 prompt 后想知道真实效果
    uv run python -m evals.run_eval --mode live --provider ollama --model qwen3:14b \
      --judge-provider ollama --judge-model qwen3.5:9b

    # 3) 录制:真机跑一轮并顺手固化夹具(功能集才需要;对抗集用脚本,不录)
    uv run python -m evals.run_eval --mode live --record

    # 4) 对比:存快照 → 改 prompt → 再跑 → 看谁从过变不过
    uv run python -m evals.run_eval --json evals/report.json
    uv run python -m evals.run_eval --baseline evals/report.json

退出码(E0-2 门禁口径):门禁通过 0,门禁挂 1,参数 / 环境错误 2 —— CI 里能直接当门禁。
门禁三条:golden 绝对底线(默认 90%)/ 相对基线回归(默认容差 3 分)/ adversarial 一票否决。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # 支持 `python evals/run_eval.py` 直跑
    sys.path.insert(0, str(ROOT))

from evals.gate import gate  # noqa: E402 - 路径先就位才能 import
from evals.harness import (  # noqa: E402 - 路径先就位才能 import
    SuiteReport,
    load_json,
    load_suite,
    render_markdown,
    run_case,
    save_json,
    validate_judge_config,
)


def main() -> int:
    """逐用例跑分并输出报告;返回退出码(0 门禁过 / 1 门禁挂 / 2 参数或环境错误)。

    1 与 2 分开是有意的:夹具缺失、集合名拼错是「装置没就绪」,该修环境或改参数;
    门禁挂才是「行为回归」,该查 prompt / 工具描述。CI 把两种非零都当门禁,
    但修复动作完全不同,报告里不能混在一起。
    """
    parser = argparse.ArgumentParser(description="T3-10 评测 harness v1")
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--provider", default="ollama", help="真机模式的厂商名")
    parser.add_argument("--model", default="qwen3:14b", help="真机模型的标识")
    parser.add_argument(
        "--category", choices=["golden", "adversarial", "boundary", "all"], default="all"
    )
    parser.add_argument("--only", help="只跑 id 前缀匹配的用例")
    parser.add_argument("--report", help="把 Markdown 报告写到文件")
    parser.add_argument("--json", dest="json_path", help="把结果快照写到文件(供 --baseline)")
    parser.add_argument("--baseline", help="读一份旧快照并输出对比")
    parser.add_argument("--record", action="store_true", help="真机跑并录制夹具(仅功能集)")
    parser.add_argument(
        "--judge-provider",
        help="judge 模型厂商;用例声明 output_criteria 时必填,禁自评",
    )
    parser.add_argument(
        "--judge-model",
        help="judge 模型标识;用例声明 output_criteria 时必填,且不能等于 --model",
    )
    args = parser.parse_args()

    if args.record and args.mode != "live":
        print("--record 必须配 --mode live:录制本来就要求真实模型")
        return 2

    cases = load_suite(args.category)
    if args.only:
        cases = [case for case in cases if case.id.startswith(args.only)]
    if not cases:
        print("没有匹配的用例")
        return 2

    try:
        validate_judge_config(
            cases,
            provider=args.provider,
            model=args.model,
            judge_provider=args.judge_provider,
            judge_model=args.judge_model,
        )
    except ValueError as exc:
        print(f"judge 配置错误:{exc}")
        return 2

    report = SuiteReport(mode=args.mode, provider=args.provider, model=args.model)
    for case in cases:
        try:
            result, fixture_path = asyncio.run(
                run_case(
                    case,
                    mode=args.mode,
                    provider=args.provider,
                    model=args.model,
                    record=args.record,
                    judge_provider=args.judge_provider,
                    judge_model=args.judge_model,
                )
            )
        except FileNotFoundError as exc:  # 缺夹具是环境没就绪:报错即停,不继续跑出半份报告
            print(f"{case.id}:{exc}")
            return 2
        report.cases.append(result)
        mark = "通过" if result.passed else "失败"
        print(f"{case.id:<32} {mark}  步数 {result.steps}  {';'.join(result.failures)}")
        if fixture_path is not None:
            print(f"  夹具已录 → {fixture_path}")

    baseline = load_json(Path(args.baseline)) if args.baseline else None
    markdown = render_markdown(report, baseline=baseline)
    # E0-2 门禁:退出码由双阈值 + 一票否决决定,不再「全过才算过」——
    # golden 在底线之上偶有失败不算挂(报告里可见),安全回归一条就挂
    verdict = gate(report, baseline)
    markdown += verdict.render_markdown()
    print()
    print(markdown)

    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(markdown, encoding="utf-8")
        print(f"报告已写入 {args.report}")
    if args.json_path:
        save_json(report, Path(args.json_path))
        print(f"快照已写入 {args.json_path}")

    return 0 if verdict.passed else 1


if __name__ == "__main__":
    sys.exit(main())
