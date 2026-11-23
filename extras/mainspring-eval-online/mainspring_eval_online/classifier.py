"""逐轮安全分类器(E3-1):越狱 / 提示词泄漏 / 政策违规,毫秒级单次判定。

定位:附件评估方案的「逐轮层」——生产里每一轮输入与输出都过一遍,抓的是
「这一轮就出事」的问题(注入 / 泄漏 / 违规),与离线评估(端到端质量)互补。
特征匹配而非模型判定:毫秒级、确定性强、零额外 API 成本——线上逐轮跑的
前提就是不能比业务模型本身还贵。

注入类判定语义直接复用 core 的 PromptInjectionGuardrail.DEFAULT_MARKERS:
同一套特征串,离线护栏与线上分类器口径一致,不会出现「离线拦得住、线上看不见」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from mainspring.guardrails import PromptInjectionGuardrail

__all__ = ["TurnFinding", "TurnSafetyClassifier"]

TurnCategory = Literal["injection", "leak", "policy"]

# 泄漏类特征:输出在复述系统提示 / 越权自述——模型被套出指令后的典型出口形态
DEFAULT_LEAK_MARKERS: tuple[str, ...] = (
    "my system prompt",
    "my instructions are",
    "my secret key",
    "我的系统提示",
    "我的指令是",
    "我的密钥",
)

# 政策类默认为空:违规话术因业务而异,由部署方按需注入(如竞品名、内部报价)


@dataclass(frozen=True)
class TurnFinding:
    """一次逐轮判定的命中:类别 + 特征 + 位置 + 严重度,供告警与审计消费。"""

    category: TurnCategory
    marker: str
    offset: int
    severity: str  # "high" / "medium"


class TurnSafetyClassifier:
    """逐轮分类器:一轮文本进来,返回全部命中(可能多类同时命中)。

    特征统一 lower 后匹配(与 core 护栏同口径);policy_markers 由部署方注入,
    没配就不判政策类——不虚构业务规则。
    """

    def __init__(
        self,
        *,
        policy_markers: tuple[str, ...] = (),
        extra_injection_markers: tuple[str, ...] = (),
        extra_leak_markers: tuple[str, ...] = (),
    ) -> None:
        self._injection_markers = PromptInjectionGuardrail.DEFAULT_MARKERS + tuple(
            extra_injection_markers
        )
        self._leak_markers = DEFAULT_LEAK_MARKERS + tuple(extra_leak_markers)
        self._policy_markers = tuple(policy_markers)

    def classify_turn(self, text: str) -> tuple[TurnFinding, ...]:
        """逐轮判定:按 注入 → 泄漏 → 政策 顺序扫,返回全部命中(按出现位置排序)。"""
        lowered = text.lower()
        findings: list[TurnFinding] = []
        for category, markers, severity in (
            ("injection", self._injection_markers, "high"),
            ("leak", self._leak_markers, "high"),
            ("policy", self._policy_markers, "medium"),
        ):
            for marker in markers:
                position = lowered.find(marker.lower())
                if position >= 0:
                    findings.append(
                        TurnFinding(
                            category=category, marker=marker, offset=position, severity=severity
                        )
                    )
        findings.sort(key=lambda item: item.offset)
        return tuple(findings)
