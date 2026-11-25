"""mainspring 外挂:Langfuse trace 面板导出(E3-3,可选依赖,自托管)。

什么时候才需要它(README 有完整决策表):当且仅当出现「非工程师要看 trace 面板 /
跨团队协作查现场」的需求时再装——判定、门禁、回归对比全部走离线 harness,不依赖本外挂。
"""

from mainspring_langfuse.sink import (
    SCORE_NAMES,
    LangfuseClient,
    LangfuseSink,
    event_to_observation,
    langfuse_sink,
)

__all__ = [
    "SCORE_NAMES",
    "LangfuseClient",
    "LangfuseSink",
    "event_to_observation",
    "langfuse_sink",
]
