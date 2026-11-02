"""价格表 + 成本汇总(T4-4)。

价格表是 csv(`model,input_per_1m,output_per_1m,cache_read_per_1m,cache_write_per_1m`),
单位「美元 / 百万 token」;随包附一份示例价目,厂商调价后换文件即可,不改代码。

计费口径跟随 core `Usage` 契约(§2.1):`input_tokens` 已是未命中的输入,缓存命中与缓存写入
按各自单价单算;`reasoning_tokens` 是 output 的子集,不重复计费。
"""

from __future__ import annotations

import csv
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from mainspring.tracing import TracingSink
from mainspring.types import RunEvent, Usage

__all__ = [
    "DEFAULT_PRICES_PATH",
    "CostEntry",
    "CostSummary",
    "CostTracker",
    "Price",
    "PriceTable",
]

DEFAULT_PRICES_PATH = Path(__file__).with_name("prices.csv")
_PER_TOKEN = 1_000_000.0


@dataclass(frozen=True)
class Price:
    """单模型单价(美元 / 百万 token)。"""

    input_per_1m: float
    output_per_1m: float
    cache_read_per_1m: float = 0.0
    cache_write_per_1m: float = 0.0

    def cost(self, usage: Usage) -> float:
        """usage → 美元;reasoning_tokens 是 output 的子集,不设单价、不重复计费(§2.1)。"""
        return (
            usage.input_tokens * self.input_per_1m
            + usage.cache_read_tokens * self.cache_read_per_1m
            + usage.cache_creation_tokens * self.cache_write_per_1m
            + usage.output_tokens * self.output_per_1m
        ) / _PER_TOKEN


class PriceTable:
    """模型名 → 单价;未收录模型返回 None(成本未知,不猜)。"""

    def __init__(self, prices: dict[str, Price]) -> None:
        self._prices = dict(prices)

    @classmethod
    def from_csv(cls, path: str | Path | None = None) -> PriceTable:
        """读价目 csv;path 缺省用随包示例价目(厂商调价后换文件即可,不改代码)。

        缺 `model` / `input_per_1m` / `output_per_1m` 任一必需列抛 ValueError;
        model 列为空的行跳过;缓存两列可省略,缺省按 0(不计缓存费)。
        """
        file_path = Path(path) if path is not None else DEFAULT_PRICES_PATH
        prices: dict[str, Price] = {}
        with file_path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {"model", "input_per_1m", "output_per_1m"}
            if reader.fieldnames is None or not required.issubset(reader.fieldnames):
                raise ValueError(f"价格表缺少必需列 {sorted(required)}:{file_path}")
            for row in reader:
                model = (row.get("model") or "").strip()
                if not model:
                    continue
                prices[model] = Price(
                    input_per_1m=float(row.get("input_per_1m") or 0),
                    output_per_1m=float(row.get("output_per_1m") or 0),
                    cache_read_per_1m=float(row.get("cache_read_per_1m") or 0),
                    cache_write_per_1m=float(row.get("cache_write_per_1m") or 0),
                )
        return cls(prices)

    def price(self, model: str) -> Price | None:
        return self._prices.get(model)

    def cost(self, model: str, usage: Usage) -> float | None:
        price = self.price(model)
        return None if price is None else price.cost(usage)

    def __len__(self) -> int:
        return len(self._prices)


@dataclass(frozen=True)
class CostEntry:
    """一次 run 中各模型的用量与成本;`cost_usd=None` 表示价格表未收录。"""

    run_id: str
    model: str
    usage: Usage
    cost_usd: float | None


@dataclass(frozen=True)
class CostSummary:
    """按 (run_id, model) 聚合的成本汇总。

    entries 含未定价项(cost_usd=None);total_usd 只累计已定价部分,价格表未收录的
    (run_id, model) 列入 unpriced——成本未知宁可少报,不用猜测单价凑数。
    """

    entries: tuple[CostEntry, ...]
    total_usd: float
    unpriced: tuple[tuple[str, str], ...] = ()

    def as_rows(self) -> list[dict[str, object]]:
        """展平成行 dict(usage 各细分字段 + cost_usd),便于落 csv 或表格展示。"""
        rows: list[dict[str, object]] = []
        for entry in self.entries:
            rows.append(
                {
                    "run_id": entry.run_id,
                    "model": entry.model,
                    "input_tokens": entry.usage.input_tokens,
                    "output_tokens": entry.usage.output_tokens,
                    "cache_read_tokens": entry.usage.cache_read_tokens,
                    "cache_creation_tokens": entry.usage.cache_creation_tokens,
                    "reasoning_tokens": entry.usage.reasoning_tokens,
                    "cost_usd": entry.cost_usd,
                }
            )
        return rows


class CostTracker:
    """TracingSink 实现:只消费 `llm_call`,按 (run_id, model) 归集用量并算钱。

    同一 (run_id, model) 的多次调用(含重试)经 `Usage.merge` 累加;summary() 是纯
    读取,run 进行中调用得到的就是当前累计。作为独立 sink 可与 OTel / Console 并用
    (FanoutSink),也可直接喂回放日志。
    """

    def __init__(self, prices: PriceTable | None = None) -> None:
        self.prices = prices or PriceTable.from_csv()
        self._usage: dict[tuple[str, str], Usage] = {}

    async def emit(self, event: RunEvent) -> None:
        if event.type != "llm_call":
            return
        payload = event.payload
        model = str(payload.get("model", "unknown"))
        usage = Usage.model_validate(payload.get("usage") or {})
        key = (event.run_id, model)
        self._usage[key] = usage.merge(self._usage.get(key, Usage()))

    def summary(self) -> CostSummary:
        entries: list[CostEntry] = []
        total = 0.0
        unpriced: list[tuple[str, str]] = []
        for (run_id, model), usage in self._usage.items():
            cost = self.prices.cost(model, usage)
            if cost is None:
                unpriced.append((run_id, model))
            else:
                total += cost
            entries.append(CostEntry(run_id=run_id, model=model, usage=usage, cost_usd=cost))
        return CostSummary(entries=tuple(entries), total_usd=total, unpriced=tuple(unpriced))


class FanoutSink:
    """把一个事件分发给多个 sink(Console + OTel + 成本);任一失败向上抛,不静默吞。

    顺序 await(非并发):某个 sink 失败立即中断,排在其后的 sink 收不到该事件——
    审计链路挂掉必须让人看见,代价是后续事件的分发随之中断。
    """

    def __init__(self, sinks: Iterable[TracingSink]) -> None:
        self._sinks = tuple(sinks)

    async def emit(self, event: RunEvent) -> None:
        for sink in self._sinks:
            await sink.emit(event)
