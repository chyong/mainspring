"""示例:Langfuse 评估回写闭环(E3-4)——trace 面板 + 五类 score + 可靠 flush。

前置(本地 v4 栈,数据主体在 mainspring/langfuse-v4-data/,ClickHouse 用 Linux 卷):

    docker compose -f docker-compose.langfuse-v4.yml up -d
    uv run python examples/langfuse_eval_loop.py

密钥是本地 compose 里的一次性假值,生产请走 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY。
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

# 示例依赖仓库本地的 evals/(评测层不进 extras 依赖):以脚本方式运行时把仓库根加进 path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mainspring.types import RunEvent, Usage
from mainspring_langfuse import SCORE_NAMES, langfuse_sink

HOST = os.getenv("LANGFUSE_HOST", "http://127.0.0.1:3001")
PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY", "pk-lf-local-mainspring")
SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY", "sk-lf-local-mainspring")
# 每次运行换 ID:score_id = {run_id}:{name} 是全局幂等键,固定 RUN_ID 会把新分数
# 覆盖到旧 trace 上(同一个 score_id 只能指向一条 trace),历史样本就被篡改了。
RUN_ID = f"eval-demo-{uuid.uuid4().hex[:8]}"


def _event(type_: str, payload: dict, step_id: int = 0) -> RunEvent:
    return RunEvent(
        run_id=RUN_ID,
        parent_run_id=None,
        step_id=step_id,
        seq=step_id,
        type=type_,  # type: ignore[arg-type]
        payload=payload,
    )


async def main() -> None:
    # with 退出 = flush + shutdown;短脚本不 flush 会丢尾帧,这是显式纪律
    with langfuse_sink(public_key=PUBLIC_KEY, secret_key=SECRET_KEY, host=HOST) as sink:
        await sink.emit(_event("run_started", {"agent_name": "calc"}))
        await sink.emit(_event("llm_call", {"model": "qwen3:14b", "finish_reason": "stop"}, 1))
        await sink.emit(
            _event(
                "tool_call",
                {"name": "multiply", "result": {"content": "444", "is_error": False}},
                2,
            )
        )
        await sink.emit(
            _event(
                "run_finished",
                {
                    "agent_name": "calc",
                    "total_usage": Usage(input_tokens=12, output_tokens=4).model_dump(),
                },
                3,
            )
        )

        trace_id = sink.trace_id_for_run(RUN_ID)
        if trace_id is None:
            raise RuntimeError("run 已收尾但 trace_id 未登记,检查 emit 顺序")

        scores: dict[str, tuple[float | str, str, str]] = {
            "judge_quality": (5, "NUMERIC", "工具链与答案都正确"),
            "deterministic_pass": (1, "BOOLEAN", "tool_names 匹配"),
            "end_state_pass": (1, "BOOLEAN", "端态预言机通过"),
            "pass_k": (1, "NUMERIC", "回放模式声明 pass_k=3,报告口径标忽略"),
            "cost_tokens": (16, "NUMERIC", "12 input + 4 output"),
        }
        assert set(scores) == set(SCORE_NAMES)
        for name, (value, data_type, comment) in scores.items():
            sink.score_run(
                RUN_ID,
                name=name,
                value=value,
                data_type=data_type,
                comment=comment,
                score_id=f"{RUN_ID}:{name}",  # 幂等:重跑覆盖同一条,不堆样本
            )
        print(f"trace_id: {trace_id}")
        print(f"scores: {', '.join(SCORE_NAMES)}")

    print(f"flush + shutdown 完成。面板: {HOST}")


if __name__ == "__main__":
    asyncio.run(main())
