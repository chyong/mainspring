"""录制 judge 评分夹具:让声明了 output_criteria 的用例在 CI 里零 API 可回放。

运行(本机 Ollama 已起):

    uv run python scripts/record_judge_fixture.py --case calc_chain \
      --provider ollama --model qwen3:14b \
      --judge-provider ollama --judge-model qwen3.5:9b

业务轨迹仍走既有回放夹具(不改业务基线),只有 judge 自己的评分调用被录到
`evals/fixtures_judge/{provider}/{model}/{case}.json`。judge 必须与业务模型不同,
否则就是自评——脚本会直接拒绝。rubric 文本或 judge prompt 改了要重录本夹具。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # 支持 `python scripts/record_judge_fixture.py` 直跑
    sys.path.insert(0, str(ROOT))

from mainspring import Runner  # noqa: E402 - 路径先就位才能 import
from mainspring.errors import MainspringError  # noqa: E402
from mainspring.testing import fixture_path  # noqa: E402

from evals.harness import (  # noqa: E402
    EventLog,
    _build_env,
    _replay_model,
    _trace_text,
    build_agent,
    load_suite,
)
from evals.scorers.judge import (  # noqa: E402
    DEFAULT_RUBRIC,
    FIXTURES_DIR,
    build_judge_model,
    score_trace,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="录制 judge 评分夹具")
    parser.add_argument("--case", required=True, help="要录制 judge 夹具的用例 id")
    parser.add_argument("--provider", default="ollama", help="业务 agent 的 provider")
    parser.add_argument("--model", default="qwen3:14b", help="业务 agent 的模型")
    parser.add_argument("--judge-provider", default="ollama", help="judge 的 provider")
    parser.add_argument("--judge-model", required=True, help="judge 的模型(必须与业务不同)")
    return parser.parse_args()


async def record(args: argparse.Namespace) -> int:
    if (args.provider, args.model) == (args.judge_provider, args.judge_model):
        raise MainspringError("禁自评:judge 不能与被评 agent 是同一个 provider/model")

    case = next((item for item in load_suite("all") if item.id == args.case), None)
    if case is None:
        raise MainspringError(f"找不到用例 {args.case}")
    if not case.expect.output_criteria:
        raise MainspringError(f"用例 {args.case} 未声明 output_criteria,不需要 judge 夹具")

    # 业务轨迹走既有夹具:录 judge 不该顺手改掉业务黄金基线
    env = _build_env(case.env) if case.env else None
    agent = build_agent(case, _replay_model(case, args.provider, args.model), env)
    log = EventLog()
    result = await Runner(sink=log).run(agent, case.prompt)

    criteria = case.expect.output_criteria
    rubric = DEFAULT_RUBRIC if criteria is True else str(criteria)
    judge = build_judge_model(args.judge_provider, args.judge_model)
    verdict = await score_trace(
        case.id,
        case.prompt,
        rubric,
        _trace_text(log, result),
        judge_provider=args.judge_provider,
        judge_model=args.judge_model,
        mode="live",
        record=True,
        use_cache=False,  # 录制必须真调一次,不能拿旧分充数
        model=judge,
    )
    path = fixture_path(FIXTURES_DIR, args.judge_provider, args.judge_model, case.id)
    print(f"judge {args.judge_provider}/{args.judge_model}: {verdict.score}/5 —— {verdict.reason}")
    print(f"夹具已写入 {path}")
    return 0


def main() -> int:
    return asyncio.run(record(parse_args()))


if __name__ == "__main__":
    sys.exit(main())
