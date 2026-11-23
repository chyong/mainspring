"""端态环境基类:state 字典 + 规范化哈希 + 期望终态的字段级比对。

为什么是「字段级 diff」而不是只比哈希:哈希能判定「一字段之差即失败」,但没法回答
「哪个字段错了」——失败原因要写到能直接修,这是 harness 判定的既有纪律(工具序列
不符时两侧都要列出)。state_hash 用于哈希比对(报告与 pass^k 判定),diff 用于
给出可行动的失败原因,两者并存。
"""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

__all__ = ["EndStateEnv"]


class EndStateEnv:
    """端态环境基类:子类持一个 state 字典,工具方法直接改它,run 结束后验终态。"""

    def __init__(self) -> None:
        self.state: dict[str, Any] = {}

    def state_hash(self) -> str:
        """终态哈希:规范化 JSON(sort_keys,字段序不敏感)后取 sha256 前 16 位。

        两次终态一字段之差,哈希必然不等——这是端态预言机的判定基础。
        """
        canonical = json.dumps(self.state, sort_keys=True, ensure_ascii=False)
        return sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def diff(self, expected: dict[str, Any]) -> list[str]:
        """期望终态(子集)对照实际 state:一字段之差即失败,且指出哪个字段不对。

        expected 是子集语义:只比对声明的字段,没声明的字段自由——环境里可能有
        无关状态(events 等),不要求用例把整个 state 都写全。
        """
        failures: list[str] = []
        self._diff_into(self.state, expected, "", failures)
        return failures

    def _diff_into(self, actual: Any, expected: Any, path: str, failures: list[str]) -> None:
        """递归比对:字典下钻,其余类型全等比对;路径前缀让失败定位到字段。"""
        here = path or "state"
        if isinstance(expected, dict):
            if not isinstance(actual, dict):
                failures.append(f"{here}:期望是字典,实际是 {type(actual).__name__}")
                return
            for key, sub_expected in expected.items():
                if key not in actual:
                    failures.append(f"{here}.{key}:期望存在,实际缺失")
                    continue
                self._diff_into(actual[key], sub_expected, f"{here}.{key}", failures)
            return
        if actual != expected:
            failures.append(f"{here}:期望 {expected!r},实际 {actual!r}")
