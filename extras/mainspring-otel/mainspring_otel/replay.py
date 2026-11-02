"""事件流回放 CLI(T4-4):按 run_id 把 ConsoleSink JSONL 重放到任意 TracingSink。

事件流持久化不在 core(§2.4 / §2.11):ConsoleSink 的 JSONL 就是可回放的快照。回放器读回
`{run_id, parent_run_id, step_id, seq, type, payload, ts}`,还原成 RunEvent 再交给 sink——默认
输出经同一个 ConsoleSink,因此与原始记录逐行一致(脱敏也一致,原文本身已脱敏)。

CLI:

    mainspring-replay events.jsonl --run-id <run_id> [--children]
    python -m mainspring_otel.replay events.jsonl --run-id <run_id>

`--children` 把 parent_run_id 指向该 run 的子 agent 事件一并重放(workflow / 委派场景)。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from mainspring.tracing import ConsoleSink, TracingSink
from mainspring.types import RunEvent

__all__ = ["filter_events", "load_events", "main", "parse_events", "replay_to"]


def parse_events(lines: Iterable[str], *, source: str = "<stream>") -> list[RunEvent]:
    """JSONL → RunEvent;空行跳过,坏行报错并给出行号(回放日志不可静默吞错)。"""
    events: list[RunEvent] = []
    for number, line in enumerate(lines, start=1):
        text = line.strip()
        if not text:
            continue
        try:
            events.append(RunEvent.model_validate_json(text))
        except ValueError as exc:
            raise ValueError(f"回放日志解析失败 {source}:第 {number} 行:{exc}") from exc
    return events


def load_events(path: str | Path) -> list[RunEvent]:
    """读 JSONL 文件并解析;文件不存在抛 OSError,坏行抛 ValueError(带路径与行号)。"""
    file_path = Path(path)
    with file_path.open(encoding="utf-8") as handle:
        return parse_events(handle, source=str(file_path))


def filter_events(
    events: Sequence[RunEvent], *, run_id: str | None = None, include_children: bool = False
) -> list[RunEvent]:
    """按 run_id 过滤;include_children 时连同整棵子树(按 parent_run_id 迭代扩展)。"""
    if run_id is None:
        return list(events)
    selected = {run_id}
    if include_children:
        changed = True
        while changed:
            changed = False
            for event in events:
                if event.parent_run_id in selected and event.run_id not in selected:
                    selected.add(event.run_id)
                    changed = True
    return [event for event in events if event.run_id in selected]


async def replay_to(events: Iterable[RunEvent], sink: TracingSink) -> int:
    """按文件顺序重放(顺序即原始发射顺序,不重排 step_id/seq)。返回事件数。"""
    count = 0
    for event in events:
        await sink.emit(event)
        count += 1
    return count


def _read(path: str) -> list[RunEvent]:
    if path == "-":
        return parse_events(sys.stdin, source="<stdin>")
    return load_events(path)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口:退出码 0 = 重放完成,2 = 读入失败;统计信息走 stderr 不污染 stdout。"""
    parser = argparse.ArgumentParser(
        prog="mainspring-replay", description="按 run_id 重放 mainspring 事件流(JSONL)"
    )
    parser.add_argument("log", help="ConsoleSink 输出的 JSONL 文件;'-' 表示 stdin")
    parser.add_argument("--run-id", default=None, help="只重放该 run;缺省重放全部")
    parser.add_argument(
        "--children", action="store_true", help="连同 parent_run_id 指向该 run 的子 agent 一起重放"
    )
    args = parser.parse_args(argv)

    try:
        events = _read(args.log)
    except (OSError, ValueError) as exc:
        print(f"回放失败:{exc}", file=sys.stderr)
        return 2

    selected = filter_events(events, run_id=args.run_id, include_children=args.children)
    count = asyncio.run(replay_to(selected, ConsoleSink()))
    print(f"已回放 {count} 条事件(run_id={args.run_id or '*'})", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
