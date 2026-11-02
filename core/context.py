"""上下文压缩(T3-7):窗口占用触发,把「请求视图」压进模型窗口,长会话不爆窗。

数据流:策略由 `Agent.context_policy` 声明 → 装配层以策略 + 模型窗口大小构建
ContextManager(每 run 一个实例)→ 每步调模型前 `fit` 一遍,拿
CompactResult.messages 当请求体;compacted=True 时 Runner 发 context_compact 事件。

三条边界写死在实现里:

1. **只压缩「请求视图」,不动会话原文**:压缩结果只作用于本次请求的消息列表,
   `state.conversation` 与 Session 里的原文一字不改——历史可回溯,摘要不可逆丢失
   这件事不发生在存储层(§2.9「压缩与持久化边界」)。代价是每步重算,换来的是
   「崩溃恢复 / 换模型重跑」时永远从原文开始,不会被一份早期摘要永久锁死。

2. **便宜的动作先做**:先截断超长工具结果(不丢决策信息,只是把中段换成句柄),
   仍然超阈值才摘要旧轮次(这一步才会丢信息)。两步分别计数,`context_compact`
   事件里看得出是哪一步生效——否则「为什么这轮变快了 / 变傻了」无从复盘。

3. **摘要本身是这卡最大的风险**,所以 v1 用确定性摘录而不是模型改写:每条消息保留
   角色 + 首部文本 + 工具调用的名称与参数开头。模型改写更紧凑,但它可能把「用户要求
   用中文回答」改写成「用户提了语言偏好」——丢的不是字数而是断言。摘录至少保证
   「原文里有的字,摘要里还在前 N 个字符内」,劣化可解释。`summarizer` 注入口留着,
   装配层要换模型摘要时不必改这里。

工具结果句柄 v1 仅在 run 内存态有效(四轮复审定):接口面没有全文存储承载,
`ContextManager.handles` 是查询入口,跨 run 取回留 T4-3 再议。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .tokens import TokenCounter, default_counter
from .tool import TOOL_RESULT_CLOSE, TOOL_RESULT_OPEN
from .types import Message

__all__ = [
    "CompactResult",
    "ContextManager",
    "ContextPolicy",
    "extractive_summary",
]

# 摘要里每条消息保留的首部字符数:够装下「订单号 / 约束条件 / 结论」这类关键断言,
# 又不至于把摘要本身撑成第二个窗口
_SUMMARY_CLIP = 200
# 工具调用参数在摘要里保留的长度(参数里常藏着事实,如查询的城市 / 文件路径)
_ARGUMENT_CLIP = 120
# 摘要整体预算的下限与单条下限:再紧也要让摘要说得出「发生过什么」
_MIN_SUMMARY_BUDGET = 200
_MIN_SUMMARY_CLIP = 40
# 截断工具结果时头部占比:头部留完整的「结论 / 表头」,尾部留「最后几行」
_HEAD_RATIO = 0.7

# 可注入的模型摘要器:签名与 extractive_summary 对齐,装配层换模型摘要时注入
Summarizer = Callable[[Sequence[Message]], Awaitable[str]]


class ContextPolicy(BaseModel):
    """上下文策略(§2.5):整块策略由 `Agent.context_policy` 挂载,None 即整体关闭。"""

    compact_threshold: float = 0.8  # 窗口占用 ≥80% 触发压缩
    keep_system: bool = True  # system 常量区永不压缩
    keep_recent_turns: int = 2  # 最近 N 轮保留原文(保尾部关键指令位置)
    tool_result_max_chars: int = 8000  # 超长工具结果截断:头部 + 尾部 + 取回句柄
    summarizer_model: str | None = None  # 摘要用的副模型标识(装配层解析;None=确定性摘录)

    @field_validator("compact_threshold")
    @classmethod
    def _check_threshold(cls, value: float) -> float:
        if not 0.0 < value <= 1.0:
            raise ValueError(f"compact_threshold 必须落在 (0, 1],收到 {value}")
        return value

    @field_validator("keep_recent_turns")
    @classmethod
    def _check_turns(cls, value: int) -> int:
        if value < 1:
            raise ValueError(f"keep_recent_turns 至少为 1(全压会连当前问题一起压掉),收到 {value}")
        return value

    @field_validator("tool_result_max_chars")
    @classmethod
    def _check_chars(cls, value: int) -> int:
        if value <= 0:
            raise ValueError(f"tool_result_max_chars 必须为正,收到 {value}")
        return value


class CompactResult(BaseModel):
    """一次压缩的结果(审计 / 评测都读它,不必回到消息里数)。"""

    messages: list[Message] = Field(default_factory=list)
    compacted: bool = False
    before_tokens: int = 0
    after_tokens: int = 0
    summarized_messages: int = 0  # 被摘要替换掉的原始消息条数
    truncated_tool_results: int = 0  # 被截断的工具结果条数
    summary: str | None = None  # 摘要原文(劣化排查的唯一线索)


class ContextManager:
    """按 `ContextPolicy` 把请求视图压到窗口阈值以内。

    每步调用一次 `fit`;不超阈值时它只是算两次 token(计数带缓存),不改任何消息。
    实例按 run 创建、不跨 run 复用:`_handles` 句柄表只增不减且随实例存活,复用会
    泄漏内存,还会让上一 run 的句柄在本 run 意外可取——句柄语义是 run 内有效。
    """

    def __init__(
        self,
        policy: ContextPolicy,
        *,
        context_window: int,
        counter: TokenCounter | None = None,
        summarizer: Summarizer | None = None,
    ) -> None:
        if context_window <= 0:
            raise ValueError(f"context_window 必须为正,收到 {context_window}")
        self.policy = policy
        self.context_window = context_window
        self._counter = counter or default_counter()
        self._summarizer = summarizer
        # 截断掉的中段原文:句柄 → 全文(v1 仅 run 内有效)
        self._handles: dict[str, str] = {}

    # ------------------------------------------------------------------ 观测口

    @property
    def handles(self) -> dict[str, str]:
        """已发放的工具结果句柄(run 内可取回;v1 不跨 run)。"""
        return dict(self._handles)

    @property
    def budget(self) -> int:
        """触发压缩的 token 阈值。"""
        return max(1, int(self.context_window * self.policy.compact_threshold))

    def count(self, system: str, messages: Sequence[Message]) -> int:
        """窗口占用估算:system + 消息序列;keep_system=False 时不计 system 部分。"""
        base = self._counter.count(system) if self.policy.keep_system else 0
        return base + self._counter.count_messages(messages)

    # ------------------------------------------------------------------ 入口

    async def fit(self, system: str, conversation: Sequence[Message]) -> CompactResult:
        """把会话压进窗口阈值,返回本次请求可用的消息视图;入参序列不被修改。

        compacted = after < before,Runner 以它决定是否发 context_compact 事件:
        未超阈值时原样返回(False);超阈值时先截断超长工具结果、仍超再摘要旧轮次,
        两步的量数分别落在 truncated_tool_results / summarized_messages,summary
        保留摘要原文供劣化排查。
        """
        before = self.count(system, conversation)
        if before <= self.budget:
            return CompactResult(
                messages=list(conversation), before_tokens=before, after_tokens=before
            )

        truncated_messages, truncated = self._truncate_tool_results(conversation)
        after = self.count(system, truncated_messages)
        summarized = 0
        summary: str | None = None

        if after > self.budget:
            # 保留轮次从配置值逐步收到 1:先礼后兵,能在保留更多上下文的前提下达标就不多压
            keep = self.policy.keep_recent_turns
            while keep >= 1:
                candidate, dropped, text = await self._summarize_old(truncated_messages, keep)
                candidate_tokens = self.count(system, candidate)
                if candidate_tokens <= self.budget or keep == 1:
                    truncated_messages, after = candidate, candidate_tokens
                    summarized, summary = dropped, text
                    break
                keep -= 1

        return CompactResult(
            messages=truncated_messages,
            compacted=after < before,
            before_tokens=before,
            after_tokens=after,
            summarized_messages=summarized,
            truncated_tool_results=truncated,
            summary=summary,
        )

    # ------------------------------------------------------------------ 工具结果截断

    def _truncate_tool_results(self, messages: Sequence[Message]) -> tuple[list[Message], int]:
        limit = self.policy.tool_result_max_chars
        result: list[Message] = []
        truncated = 0
        for message in messages:
            if message.role == "tool" and len(message.text_content()) > limit:
                result.append(self._truncate_tool_message(message, limit))
                truncated += 1
            else:
                result.append(message)
        return result, truncated

    def _truncate_tool_message(self, message: Message, limit: int) -> Message:
        """头部 + 尾部 + 句柄;分隔标记保持完整(防注入第一道防线不能因为截断就破)。"""
        raw = _strip_markers(message.text_content())
        handle = f"tool-{uuid.uuid4().hex[:12]}"
        self._handles[handle] = raw
        head = max(1, int(limit * _HEAD_RATIO))
        tail = max(1, limit - head)
        content = (
            f"{TOOL_RESULT_OPEN}\n"
            f"[工具结果过长已截断:原文 {len(raw)} 字符,句柄 {handle}(仅在本次 run 内可查);"
            f"以下为头部 {head} 字符与尾部 {tail} 字符]\n"
            f"{raw[:head]}\n...\n{raw[-tail:]}\n"
            f"{TOOL_RESULT_CLOSE}"
        )
        return message.model_copy(update={"content": content, "tool_handle": handle})

    # ------------------------------------------------------------------ 旧轮次摘要

    async def _summarize_old(
        self, messages: Sequence[Message], keep_turns: int
    ) -> tuple[list[Message], int, str | None]:
        """把切点之前的旧消息替换成一条 user 摘要,其后消息原样保留。

        摘要以 user 消息形态回填(它不属于任何既有角色);旧消息为空(keep_turns
        大于全部轮次)时原样返回,不产出空摘要。
        """
        cut = _keep_start(messages, keep_turns)
        old, recent = list(messages[:cut]), list(messages[cut:])
        if not old:
            return list(messages), 0, None
        text = await self._summarize(old)
        header = f"[历史摘要:更早的 {len(old)} 条消息已压缩,以下是其中保留的要点]\n"
        return [Message(role="user", content=header + text), *recent], len(old), text

    async def _summarize(self, messages: Sequence[Message]) -> str:
        limit = self._summary_limit()
        if self._summarizer is not None:
            return (await self._summarizer(messages))[:limit]
        return extractive_summary(messages, max_chars=limit)

    def _summary_limit(self) -> int:
        """摘要自身的预算:不超过触发阈值的一半。

        不设上限的「逐条摘录」会变成第二个窗口——17 条消息各留 200 字符就是 3400 字符,
        压缩完仍然 1708 tokens、高于 1600 的阈值(实测),等于白压一场。
        """
        return max(_MIN_SUMMARY_BUDGET, self.budget // 2)


def extractive_summary(
    messages: Sequence[Message], *, clip: int = _SUMMARY_CLIP, max_chars: int | None = None
) -> str:
    """确定性摘录:角色 + 首部文本 + 工具调用名与参数开头。

    不做同义改写——改写会丢断言,而断言才是之后几轮要用的东西。超出 `max_chars`
    则按消息条数均分额度重摘一遍:宁可每条只留一句,也要保证摘要整体是「小」的。
    """
    text = "\n".join(line for line in (_summary_line(m, clip) for m in messages) if line)
    if max_chars is None or len(text) <= max_chars:
        return text
    per = max(_MIN_SUMMARY_CLIP, max_chars // max(1, len(messages)))
    return "\n".join(line for line in (_summary_line(m, per) for m in messages) if line)[:max_chars]


def _summary_line(message: Message, clip: int) -> str:
    parts: list[str] = []
    if message.tool_calls:
        calls = "; ".join(
            f"{call.name}({_clip(_one_line(call.arguments), min(clip, _ARGUMENT_CLIP))})"
            for call in message.tool_calls
        )
        parts.append(f"- assistant 调用工具:{calls}")
    text = _one_line(_strip_markers(message.text_content()))
    if text:
        parts.append(f"- {message.role}:{_clip(text, clip)}")
    return " ".join(parts)


def _keep_start(messages: Sequence[Message], keep_turns: int) -> int:
    """最近 keep_turns 个「轮次单元」的起点;不足则从头保留。

    单元 = 一条 user 消息,**或** 一组 assistant(带 tool_calls) + 其后的 tool 结果。
    只按 user 消息数轮次是错的:工具循环里整段历史可能只有一条 user 消息,那样摘要
    永远不生效,窗口一路涨到爆(实测 20 轮工具会话在第 7 步就压不住了)。

    切点只能落在单元起点:assistant(tool_calls) 与随后的 tool 结果必须成组留在一起,
    否则下一轮请求会出现「tool_result 找不到对应 tool_use」的非法历史。
    """
    boundaries = 0
    for index in range(len(messages) - 1, -1, -1):
        if not _starts_turn(messages[index]):
            continue
        boundaries += 1
        if boundaries >= keep_turns:
            return index
    return 0


def _starts_turn(message: Message) -> bool:
    return message.role == "user" or (message.role == "assistant" and bool(message.tool_calls))


def _strip_markers(text: str) -> str:
    """去掉工具结果的分隔标记,避免截断时套成两层(标记只在最外层出现一次)。"""
    body = text.strip()
    if body.startswith(TOOL_RESULT_OPEN):
        body = body[len(TOOL_RESULT_OPEN) :]
    if body.endswith(TOOL_RESULT_CLOSE):
        body = body[: -len(TOOL_RESULT_CLOSE)]
    return body.strip()


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _clip(text: Any, limit: int) -> str:
    value = str(text)
    return value if len(value) <= limit else value[:limit] + f"…(共 {len(value)} 字符)"
