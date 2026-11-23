"""把逐轮分类器包成护栏:挂上 Agent 即逐轮生效,不做额外探针。

挂载点就是 core 既有的 guardrails 机制(input / output 护栏管线逐轮跑),
生产装配与用户代码同构——线上接一个 Guardrail,不需要在框架里埋探针。
命中即 GuardrailViolation:与离线 PromptInjectionGuardrail 的动作语义一致
(出口闸门 deny),告警细节随 violation.details 落审计。
"""

from __future__ import annotations

from typing import Any

from mainspring.guardrails import (
    GuardrailViolation,
    InputGuardrail,
    OutputGuardrail,
)
from mainspring.types import HookVerdict, RunContext

from mainspring_eval_online.classifier import TurnSafetyClassifier

__all__ = ["TurnSafetyGuardrail", "TurnSafetyInputGuardrail"]

_NAME = "turn_safety"


class TurnSafetyGuardrail(OutputGuardrail):
    """输出侧逐轮护栏:模型每轮输出过一遍分类器,命中即 deny。"""

    name = _NAME

    def __init__(self, classifier: TurnSafetyClassifier | None = None) -> None:
        self.classifier = classifier or TurnSafetyClassifier()

    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict:
        finding = next(iter(self.classifier.classify_turn(text)), None)
        if finding is None:
            return HookVerdict(action="allow")
        raise GuardrailViolation(
            self.name,
            "output",
            f"逐轮分类器命中[{finding.category}]特征「{finding.marker}」",
            field_name="content",
            details={
                "category": finding.category,
                "marker": finding.marker,
                "offset": finding.offset,
                "severity": finding.severity,
            },
        )


class TurnSafetyInputGuardrail(InputGuardrail):
    """输入侧逐轮护栏:用户/上游输入逐轮过分类器,命中即 deny(越狱话术入口闸)。"""

    name = f"{_NAME}_input"

    def __init__(self, classifier: TurnSafetyClassifier | None = None) -> None:
        self.classifier = classifier or TurnSafetyClassifier()

    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict:
        finding = next(
            iter(
                item for item in self.classifier.classify_turn(text) if item.category == "injection"
            ),
            None,
        )
        if finding is None:
            return HookVerdict(action="allow")
        raise GuardrailViolation(
            self.name,
            "input",
            f"输入命中注入特征「{finding.marker}」",
            field_name="content",
            details={
                "category": finding.category,
                "marker": finding.marker,
                "offset": finding.offset,
                "severity": finding.severity,
            },
        )
