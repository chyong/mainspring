"""Agent 声明面与 SystemFragmentSource 装配点:一次运行的全部意图在此声明,Runner 按声明装配执行。

T1-6 落地(§2.10 / §2.11);T7-1 正名(M6,ADR-005 修订决议):机制与领域分层——

    SystemFragmentSource  system 常量区片段源 Protocol(name + resolve):run 开始时按
                          上下文动态产出注入 system 的片段;机制名,不携带领域
    StaticSkill           skill 领域包装:静态文本 skill(core 参照实现,名实相符)
    Agent                 声明式对象:name / instructions(静态或按 context 动态生成)/
                          model / model_settings / tools / system_sources / max_turns

职责边界:Agent 是纯声明 + 可选回调,自己不跑循环、不持有 run 状态;hooks /
allowed_tools / guardrails / context_policy 是 T2 / T3 管控能力的唯一注册位——
架构红线「循环体冻结」(M1):新增管控只扩注册点与对应模块,不改 runner 循环体。

依赖方向(RunContext 归 types.py 的原因):Agent 与 hooks / guardrails 都要引用
RunContext 作回调参数;若由本模块持有,agent↔hooks 会互相 import 成环,六轮终审
后统一收口到 types.py——依赖单向:本模块可 import 下游,下游不许回头。

system 常量区 = instructions + 各 source.resolve 命中片段(按声明序,落常量区尾部),
每次 run 开始时求值一次;instructions 为 Callable 时在同一点以 ctx 调用。
领域包装(skill / memory 等)实现该协议:Protocol 只认契约,实现方不必同领域。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from .context import ContextPolicy
from .guardrails import Guardrail
from .hooks import Hook
from .model import ChatModel, ModelSettings
from .tool import Tool
from .types import RunContext

__all__ = ["Agent", "StaticSkill", "SystemFragmentSource"]


@runtime_checkable
class SystemFragmentSource(Protocol):
    """system 常量区片段源(ADR-005;T7-1 正名,原 SkillSource):run 开始时按上下文
    动态产出注入 system 的片段。

    机制与领域分层(ADR-005 修订决议):本协议只描述机制——「run 开始时求值一次、
    注入 system 常量区、享受 keep_system 永不压缩」;skill / memory 等领域包装实现它,
    协议名不携带领域。契约:resolve 返回的字符串按声明序拼进常量区尾部;返回空列表 =
    本 run 不注入,不是错误。片段落 system 常量区,随之享受「永不压缩」待遇
    (policy.keep_system),所以适合放每轮都必须可见的硬约束,而不是可以进历史摘要的
    大块背景知识。
    """

    name: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]: ...


@dataclass(frozen=True)
class StaticSkill:
    """静态文本 skill,SystemFragmentSource 的 skill 领域包装(core 参照实现)。

    名实相符:它本来就是 skill(固定文本,恒命中,不读 ctx),所以保留 Skill 名;
    记忆等非 skill 领域的包装不得借「Skill」命名——领域包装的类名讲领域,机制名讲机制。
    需要按上下文动态注入时,自己实现 SystemFragmentSource。
    """

    name: str
    text: str

    async def resolve(self, ctx: RunContext[Any]) -> list[str]:
        return [self.text]


class Agent(BaseModel):
    """Agent 声明(§2.11):运行时对象,不参与 yaml 反序列化(T1-11 装配器负责构建)。

    字段即契约:每个管控字段都是对应能力的唯一声明位,Runner 只从这里读配置装配
    管道——手工构造与 yaml 装配两条路径共用同一组字段,行为天然一致。
    生效节奏:hooks / allowed_tools / guardrails 随 T2-1~T2-3 生效,output_type 随
    T3-4 生效,context_policy 随 T3-7 生效(None = 不压缩,策略整体关闭的唯一开关)。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, protected_namespaces=())

    name: str
    instructions: str | Callable[[RunContext[Any]], str]  # Callable 每 run 开始时以 ctx 求值一次
    model: ChatModel
    model_settings: ModelSettings | None = None  # temperature 等的唯一声明位
    tools: list[Tool] = []
    # T7-1 正名(原 skills)。机制字段:注解 = 契约(SystemFragmentSource),不为领域设
    # 专属字段,领域靠实现该协议的包装类进场——StaticSkill(skill,core)/ MemoryRecall
    # (memory,extras/mainspring-memory)/ 任意自定义类(有 name + resolve 即可,鸭子
    # 类型零注册)。run 开始时各 source 求值一次,片段按声明序注入 system 常量区尾部,
    # 享受 keep_system 永不压缩。
    system_sources: list[SystemFragmentSource] = []
    hooks: list[Hook] = []  # T2-1:T2 工具级策略的唯一声明位(新增 Hook 不改循环体)
    allowed_tools: list[str] | None = None  # T2-2 白名单:精确名 + 通配符,None = 不启用
    guardrails: list[Guardrail] = []  # T2-3 输入 / 输出护栏(与主循环并行 fail-fast)
    output_type: type[BaseModel] | None = None  # T3-4 结构化输出:pydantic 模型即 schema
    context_policy: ContextPolicy | None = None  # T3-7 上下文压缩;None = 不压缩(整体关闭)
    max_turns: int = 20  # RunConfig.max_turns=None(未设置)时本值生效
