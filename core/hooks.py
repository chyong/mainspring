"""Hook 管道:所有工具级安全策略的唯一落点(HookVerdict 归 types.py)。

T2-1 落地(§2.2):

    Hook          Protocol:pre_tool_use(裁决三态)/ post_tool_use(仅观察,不裁决)
    HookAudit     单个 Hook 的裁决记录(落 RunEvent type="hook")
    HookDecision  一次 pre 的聚合结果:裁决 + 全部审计记录
    HookPipeline  按声明序执行的管道:deny 短路、Hook 异常按 deny、reason 取首个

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

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .types import HookVerdict, RunContext, ToolCall, ToolResult

__all__ = ["Hook", "HookAudit", "HookDecision", "HookPipeline"]


@runtime_checkable
class Hook(Protocol):
    """工具使用前后的策略挂点(§2.11 / §2.2)。"""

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
        """按声明序裁决:deny 短路;require_approval 记首个 reason 但继续考察(优先级)。"""
        audits: list[HookAudit] = []
        winner: HookVerdict | None = None
        for hook in self._hooks:
            hook_name = _hook_name(hook)
            try:
                verdict = await hook.pre_tool_use(call, ctx)
            except Exception as exc:  # 策略永不因 Hook 崩溃失效(§2.2)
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
        """执行后观察:返回值丢弃、异常吞掉——post 不裁决,也不影响 run 终态。"""
        for hook in self._hooks:
            try:
                await hook.post_tool_use(call, result, ctx)
            except Exception:  # 观察者失败不得影响 run
                continue


def _hook_name(hook: Hook) -> str:
    name = getattr(hook, "name", None)
    return name if isinstance(name, str) and name else type(hook).__name__
