"""Hook 管道:所有工具级安全策略的唯一落点(HookVerdict 归 types.py)。

T2-1 落地(§2.2):

    Hook          Protocol:pre_tool_use(裁决三态)/ post_tool_use(仅观察,不裁决)
    HookAudit     单个 Hook 的裁决记录(落 RunEvent type="hook")
    HookDecision  一次 pre 的聚合结果:裁决 + 全部审计记录
    HookPipeline  按声明序执行的管道:deny 短路、Hook 异常按 deny、reason 取首个
    PermissionHook 内置权限白名单(T2-2):精确名 + 通配符,由 Runner 按 Agent.allowed_tools
                 自动前置——读型 agent 根本拿不到写工具

裁决语义(§2.2 定稿):

- 三态:allow / deny / require_approval;优先级 deny > require_approval > allow;
- deny 一律立即转 is_error 的 ToolResult 回填,模型可改道重试(与审批 deny 共用回填管道);
- require_approval 只由 pre_tool_use 产出,交 Runner 挂起(T2-7);多个 Hook 同时要求审批时
  reason 取声明序首个(与 deny 短路同精神:首个裁决最具决定性,不拼接);
- Hook 自身抛异常按 deny 处理并记审计事件——策略永不因 Hook 崩溃而失效;
- post_tool_use 仅观察 / 审计:返回值被忽略、异常被吞掉,不参与任何裁决(三态只在 pre 生效);
- 新增 Hook 只改 `Agent.hooks` 声明,Runners 循环体不动(M1 红线:循环体冻结)。

扫描顺序说明:require_approval 不短路后续 Hook——否则「deny > require_approval」的优先级
无法成立(先要求审批、后有人说禁,应判禁);deny 才短路。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any, Protocol, runtime_checkable

from .logconf import run_prefix
from .types import HookVerdict, RunContext, ToolCall, ToolResult

_logger = logging.getLogger("mainspring.hooks")

__all__ = [
    "Hook",
    "HookAudit",
    "HookDecision",
    "HookPipeline",
    "PermissionHook",
    "build_pipeline",
]


@runtime_checkable
class Hook(Protocol):
    """工具使用前后的策略挂点(§2.11 / §2.2):pre 裁决三态,post 仅观察。

    契约:pre_tool_use 返回 HookVerdict(allow / deny / require_approval),是唯一
    有裁决权的入口;post_tool_use 返回值被忽略。管道按声明序逐个 await,Hook 实现
    应快速返回——单个 Hook 的延迟会串行累加进每一次工具调用。
    """

    name: str

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict: ...

    async def post_tool_use(
        self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]
    ) -> None: ...


@dataclass(frozen=True)
class HookAudit:
    """单个 Hook 的裁决记录:落 RunEvent(type="hook",§2.4 payload 契约)。"""

    hook_name: str
    verdict: HookVerdict
    call_id: str

    def payload(self) -> dict[str, Any]:
        """按 §2.4 hook payload 契约序列化:{hook_name, verdict, reason, call_id}。"""
        return {
            "hook_name": self.hook_name,
            "verdict": self.verdict.action,
            "reason": self.verdict.reason,
            "call_id": self.call_id,
        }


@dataclass(frozen=True)
class HookDecision:
    """一次 pre_tool_use 的聚合裁决 + 审计记录(审计覆盖实际考察过的 Hook)。"""

    verdict: HookVerdict
    audits: tuple[HookAudit, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.verdict.action == "allow"

    @property
    def denied(self) -> bool:
        return self.verdict.action == "deny"

    @property
    def requires_approval(self) -> bool:
        return self.verdict.action == "require_approval"

    @property
    def reason(self) -> str | None:
        return self.verdict.reason


class HookPipeline:
    """按声明序执行的 Hook 管道;空管道一律放行(零行为变化)。

    管道本身不做回填、不发事件:裁决与审计记录交回 Runner,回填走统一 deny 管道
    (§2.4 审批 deny 与 Hook deny 同貌),事件由 Runner 在事件循环内定序发出。
    """

    def __init__(self, hooks: Sequence[Hook] = ()) -> None:
        self._hooks: tuple[Hook, ...] = tuple(hooks)

    def __len__(self) -> int:
        return len(self._hooks)

    @property
    def hooks(self) -> tuple[Hook, ...]:
        return self._hooks

    async def pre(self, call: ToolCall, ctx: RunContext[Any]) -> HookDecision:
        """按声明序裁决:deny 短路;require_approval 记首个 reason 但继续考察(优先级)。

        audits 只覆盖实际考察过的 Hook:deny 短路后,后续 Hook 既不执行也不进审计,
        所以 audits 里的 deny 至多一条(短路的那个),不存在「多条 deny 取其一」。
        """
        audits: list[HookAudit] = []
        winner: HookVerdict | None = None
        for hook in self._hooks:
            hook_name = _hook_name(hook)
            try:
                verdict = await hook.pre_tool_use(call, ctx)
            except Exception as exc:  # 策略永不因 Hook 崩溃失效(§2.2)
                # T21:裁决事件会记「按 deny 处理」,但不记是哪个 Hook 崩了、崩在哪一步;
                # 策略失效必须留痕,否则排查时只看到工具被拒、看不到原因链。
                _logger.warning(
                    "%s hook 执行失败,按 deny 处理 hook=%s error=%s",
                    run_prefix(ctx.run_id, ctx.step_id),
                    hook_name,
                    type(exc).__name__,
                )
                verdict = HookVerdict(
                    action="deny",
                    reason=(
                        f"Hook {hook_name} 执行失败,已按 deny 处理:{type(exc).__name__}: {exc}"
                    ),
                )
            audits.append(HookAudit(hook_name=hook_name, verdict=verdict, call_id=call.id))
            if verdict.action == "deny":
                winner = verdict
                break  # deny 短路:后续 Hook 不再考察
            if verdict.action == "require_approval" and winner is None:
                winner = verdict  # 首个 require_approval 决定 reason
        return HookDecision(verdict=winner or HookVerdict(action="allow"), audits=tuple(audits))

    async def post(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        """执行后观察:返回值丢弃、异常吞掉——post 不裁决,也不影响 run 终态。

        T21:吞异常不再静默。post 常承载审计 / 上报,它崩了主流程照跑,不留痕就会
        变成「数据悄悄少了」;warning 只记 hook 名与异常类型,不碰 call 参数与结果。
        """
        for hook in self._hooks:
            try:
                await hook.post_tool_use(call, result, ctx)
            except Exception as exc:  # 观察者失败不得影响 run
                _logger.warning(
                    "%s post hook 失败(已忽略) call_id=%s hook=%s error=%s",
                    run_prefix(ctx.run_id, ctx.step_id),
                    call.id,
                    _hook_name(hook),
                    type(exc).__name__,
                )
                continue


def _hook_name(hook: Hook) -> str:
    """取 name 属性;缺失或非 str 时回退类名,审计记录必须有稳定名字可落。"""
    name = getattr(hook, "name", None)
    return name if isinstance(name, str) and name else type(hook).__name__


class PermissionHook:
    """内置权限白名单(T2-2):精确名 + 通配符(`*` / `?`),未命中一律 deny。

    归属 hooks.py 而非 guardrails.py(2026-10-30 三轮复审更名,原 PermissionGuardrail):
    工具级权限是 pre_tool_use 策略,审计落 hook 事件;输入 / 输出内容护栏(T2-3)才落
    guardrail 事件(§2.4 事件分流)。deny 的 reason 面向模型,给出可用清单便于改道。
    """

    name = "permission"

    def __init__(self, allowed: Sequence[str]) -> None:
        self.allowed: tuple[str, ...] = tuple(allowed)

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if self.permits(call.name):
            return HookVerdict(action="allow")
        return HookVerdict(
            action="deny",
            reason=(
                f"工具 {call.name} 不在 allowed_tools 白名单内;"
                f"允许:{self.describe()}。请改用白名单内的工具,或直接作答。"
            ),
        )

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        """白名单不观察执行结果(仅观察类 Hook 才有事可做)。"""
        return None

    def permits(self, name: str) -> bool:
        """精确名或通配符命中即放行;fnmatchcase 不做大小写折叠,规则确定可比对。"""
        return any(fnmatchcase(name, pattern) for pattern in self.allowed)

    def describe(self) -> str:
        """白名单的人读形态:进 deny reason,帮模型改道到可用工具。"""
        return ", ".join(self.allowed) if self.allowed else "(空:禁止一切工具)"


def build_pipeline(
    hooks: Sequence[Hook] = (),
    *,
    allowed_tools: Sequence[str] | None = None,
) -> HookPipeline:
    """按 Agent 声明组装管道(§2.11):allowed_tools 非 None 时自动前置 PermissionHook。

    前置保证白名单先于用户 Hook 生效——越权调用在进入业务策略前即被拒;手工构造 Agent 与
    yaml 装配两条路径共用本函数,行为天然一致。
    """
    if allowed_tools is None:
        return HookPipeline(hooks)
    return HookPipeline([PermissionHook(allowed_tools), *hooks])
