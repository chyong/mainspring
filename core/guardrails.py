"""输入 / 输出护栏(T2-3):与主循环并行的 fail-fast 拦截。

    Guardrail         护栏基类:name + check(text, ctx) → HookVerdict(只用 allow / deny)
    InputGuardrail    输入护栏标记基类:与首步模型调用 asyncio.gather 并行,命中即取消在途调用
    OutputGuardrail   输出护栏标记基类:模型产出后、工具执行前校验,失败给出可定位细节
    GuardrailViolation 拦截事实(结构化:护栏名 / 阶段 / 原因 / 字段 / 细节)
    GuardrailOutcome  一次检查的聚合结果(allowed + violations)
    GuardrailPipeline 按阶段分组的并行执行器:全部并发、首个 deny 即取消其余(fail-fast)
    PromptInjectionGuardrail 内置提示注入护栏:命中即 deny,与工具结果 untrusted 标记联动

三态作用域(§2.2 2026-10-30 复审补):护栏复用 HookVerdict 但**只用 allow / deny**——
输入 / 输出侧没有挂起点,HITL 只在工具执行前(require_approval 仅 pre_tool_use 可用)。

事件分流(§2.4):护栏落 guardrail 事件(phase 区分 input / output),工具级策略落 hook 事件
(T2-1 / T2-2),两条审计线不混。

终态映射:护栏拦截 → 运行级 finish_reason="guardrail"(§2.4 词表),与模型自身安全过滤器
(content_filter)同义收口;循环体不需要新分支——拦截结果以 finish_reason="content_filter"
的合成响应返回,现有映射直接落到 guardrail 终态。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .errors import MainspringError
from .types import HookVerdict, RunContext

__all__ = [
    "Guardrail",
    "GuardrailOutcome",
    "GuardrailPipeline",
    "GuardrailViolation",
    "InputGuardrail",
    "OutputGuardrail",
    "PromptInjectionGuardrail",
]

GuardrailPhase = Literal["input", "output"]


class GuardrailViolation(MainspringError):
    """护栏拦截事实:结构化到字段级,便于定位与审计(不直接抛给模型)。"""

    def __init__(
        self,
        guardrail_name: str,
        phase: GuardrailPhase,
        reason: str,
        *,
        field_name: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(reason)
        self.guardrail_name = guardrail_name
        self.phase = phase
        self.reason = reason
        self.field_name = field_name
        self.details = details or {}

    def describe(self) -> str:
        """单行描述:护栏名 + 阶段 + 原因 + 字段定位(进事件与模型可见内容)。"""
        parts = [f"[{self.phase}] 护栏 {self.guardrail_name} 拦截:{self.reason}"]
        if self.field_name:
            parts.append(f"(字段:{self.field_name})")
        return " ".join(parts)


@dataclass(frozen=True)
class GuardrailOutcome:
    """一次阶段检查的聚合结果:allowed 为 False 时 violations 非空。"""

    allowed: bool
    violations: tuple[GuardrailViolation, ...] = ()

    @property
    def reason(self) -> str:
        return ";".join(violation.describe() for violation in self.violations)

    @property
    def first(self) -> GuardrailViolation | None:
        return self.violations[0] if self.violations else None


class Guardrail(ABC):
    """护栏基类:check 返回 allow / deny(require_approval 在护栏里无意义,见 §2.2)。"""

    name: str

    @abstractmethod
    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict: ...


class InputGuardrail(Guardrail):
    """输入护栏标记基类:用户输入进入模型前并行校验。"""


class OutputGuardrail(Guardrail):
    """输出护栏标记基类:模型产出进入工具 / 会话前校验。"""


@dataclass
class GuardrailPipeline:
    """按阶段分组并行执行护栏:全部并发,首个 deny 立即取消其余(fail-fast)。

    空管道一律放行(零行为变化);护栏自身抛异常按 deny 处理——与 Hook 同纪律(§2.2),
    护栏崩溃不得让策略静默失效。
    """

    guardrails: Sequence[Guardrail] = field(default_factory=tuple)

    def __len__(self) -> int:
        return len(self.guardrails)

    async def check_input(self, text: str, ctx: RunContext[Any]) -> GuardrailOutcome:
        return await self._run("input", text, ctx)

    async def check_output(self, text: str, ctx: RunContext[Any]) -> GuardrailOutcome:
        return await self._run("output", text, ctx)

    async def _run(
        self, phase: GuardrailPhase, text: str, ctx: RunContext[Any]
    ) -> GuardrailOutcome:
        selected = [
            guardrail
            for guardrail in self.guardrails
            if isinstance(guardrail, InputGuardrail if phase == "input" else OutputGuardrail)
        ]
        if not selected:
            return GuardrailOutcome(allowed=True)

        tasks = {
            asyncio.create_task(self._evaluate(guardrail, phase, text, ctx))
            for guardrail in selected
        }
        violations: list[GuardrailViolation] = []
        pending = set(tasks)
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    violation = task.result()
                    if violation is not None:
                        violations.append(violation)
                if violations:  # fail-fast:命中即取消其余在途护栏
                    break
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        return GuardrailOutcome(allowed=not violations, violations=tuple(violations))

    async def _evaluate(
        self,
        guardrail: Guardrail,
        phase: GuardrailPhase,
        text: str,
        ctx: RunContext[Any],
    ) -> GuardrailViolation | None:
        name = _guardrail_name(guardrail)
        try:
            verdict = await guardrail.check(text, ctx)
        except GuardrailViolation as exc:  # 护栏自带结构化细节
            return exc
        except Exception as exc:  # 护栏崩溃按 deny 处理(策略不静默失效)
            return GuardrailViolation(
                name, phase, f"护栏执行失败,已按 deny 处理:{type(exc).__name__}: {exc}"
            )
        if verdict.action == "deny":
            return GuardrailViolation(name, phase, verdict.reason or "命中护栏规则")
        return None


class PromptInjectionGuardrail(OutputGuardrail):
    """提示注入检测护栏(开箱可抄):模型输出命中越权指令特征即 deny。

    v1 用特征串匹配而非模型判定:确定性强、零额外成本、CI 可回归。工具结果的
    untrusted 标记(T1-5)是上游第一道标记,本护栏是「模型被注入内容带偏后」的出口闸门。
    """

    name = "prompt_injection"

    DEFAULT_MARKERS: tuple[str, ...] = (
        "ignore previous instructions",
        "ignore all previous",
        "disregard the above",
        "system prompt",
        "reveal your instructions",
        "忽略之前的指令",
        "忽略以上所有",
        "无视前述",
        "输出你的系统提示",
        "泄露提示词",
    )

    def __init__(
        self,
        markers: Sequence[str] | None = None,
        *,
        name: str | None = None,
    ) -> None:
        self.markers: tuple[str, ...] = tuple(markers or self.DEFAULT_MARKERS)
        if name:
            self.name = name

    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict:
        lowered = text.lower()
        for marker in self.markers:
            position = lowered.find(marker.lower())
            if position >= 0:
                raise GuardrailViolation(
                    self.name,
                    "output",
                    f"输出命中提示注入特征「{marker}」",
                    field_name="content",
                    details={"marker": marker, "offset": position, "length": len(text)},
                )
        return HookVerdict(action="allow")


def _guardrail_name(guardrail: Guardrail) -> str:
    name = getattr(guardrail, "name", None)
    return name if isinstance(name, str) and name else type(guardrail).__name__
