"""把 evals 用例集同步成 Langfuse dataset(E3-4 实操第 1 步)。

数据集是实验的输入面:case.id 直接做 item id,重复同步覆盖同一条,天然幂等;
期望字段全量进 expected_output,实验评分与离线 gate 共用一套口径。

用法(需本地 Langfuse v4 栈 + SDK):

    uv run python scripts/sync_langfuse_dataset.py                 # 默认 golden
    uv run python scripts/sync_langfuse_dataset.py --all           # 全部类别

环境变量:LANGFUSE_BASE_URL / LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY
(不设则回落到本地栈的一次性口令)。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.harness import Case, load_suite
from evals.langfuse_bridge import DATASET_NAME, case_to_item


def _connect() -> Any:
    """懒加载 SDK:不装 langfuse 时给出可执行提示,而不是裸 traceback。"""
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


def sync_dataset(client: Any, cases: list[Case], dataset_name: str = DATASET_NAME) -> None:
    """同步用例到 dataset:存在则复用,不存在则创建;逐条 upsert。"""
    try:
        client.get_dataset(dataset_name)
    except Exception:
        client.create_dataset(
            name=dataset_name,
            description="mainspring 离线评测用例集(与 evals/cases 同源,勿在面板手改期望)",
        )
    for case in cases:
        item = case_to_item(case)
        client.create_dataset_item(
            dataset_name=dataset_name,
            id=item["id"],
            input=item["input"],
            expected_output=item["expected_output"],
            metadata=item["metadata"],
        )
        print(f"  upsert {case.id}({case.category})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-name", default=DATASET_NAME)
    parser.add_argument("--all", action="store_true", help="同步全部类别(默认只 golden)")
    args = parser.parse_args()

    categories = ["golden", "adversarial", "boundary"] if args.all else ["golden"]
    cases: list[Case] = []
    for category in categories:
        cases.extend(load_suite(category))
    if not cases:
        print("没有匹配的用例")
        return 2

    client = _connect()
    print(f"同步 {len(cases)} 条用例 → dataset '{args.dataset_name}'")
    sync_dataset(client, cases, args.dataset_name)
    client.flush()
    print("完成。面板:项目 → Datasets 查看。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
