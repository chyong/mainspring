"""mainspring-otel:OTel 导出 + 成本统计 + 会话回放器(T4-4)。

- `OTelSink` / `otlp_sink` / `in_memory_sink`:RunEvent → run / llm / tool / guardrail span 树;
- `PriceTable` + `CostTracker` + `FanoutSink`:价格表(csv)与按 run / 模型的成本汇总;
- `replay` CLI(`mainspring-replay`):按 run_id 重放 ConsoleSink JSONL 事件流;
- redaction 默认开启:密钥与 SecretStr 不进 span 属性(复用 core `redact_payload`)。
"""

from __future__ import annotations

from .pricing import (
    CostEntry,
    CostSummary,
    CostTracker,
    FanoutSink,
    Price,
    PriceTable,
)
from .replay import filter_events, load_events, parse_events, replay_to
from .sink import DEFAULT_OTLP_ENDPOINT, OTelSink, in_memory_sink, otlp_sink

__all__ = [
    "DEFAULT_OTLP_ENDPOINT",
    "CostEntry",
    "CostSummary",
    "CostTracker",
    "FanoutSink",
    "OTelSink",
    "Price",
    "PriceTable",
    "filter_events",
    "in_memory_sink",
    "load_events",
    "otlp_sink",
    "parse_events",
    "replay_to",
]
