"""todo 会话任务清单(T10-5)与编码 Agent 装配工厂(T10-7)。

**todo 是会话内任务态,不是跨会话用户态**——后者归 mainspring-memory。
清单经 ``RunContext.deps`` 流转(遵守 core 的 deps 不变量:不进模型上下文、
不随快照持久化到模型可见层),工具只做读写与状态迁移
(pending → in_progress → completed),非法迁移显式拒绝。清单变更发
``RunEvent`` 追踪事件供前端进度面板监听;事件面是 Literal 定稿的,
复用既有类型而不是新增事件种类。

**装配件两处复用**:``build_coding_agent(model, tools, policy)`` 是 CLI(T10-8)
与 server(T11-1 起)唯一的装配入口,一处装配两端复用:

- 编码 persona 系统提示词单独文件管理(产品资产,不是代码注释),经
  ``StaticSkill`` / ``SystemFragmentSource`` 注入 system 常量区,
  不改 ``Agent`` 本体,不碰 core;
- 工具使用规范(先读后改 / edit 优先于整体重写 / todo 驱动 / diff 自查)
  与提示词版本一起进快照测试,改动须过 TestModel 回放用例;
- 预算默认档位(max_turns / token_budget 建议值)在工厂内定,
  CLI 与 server 不各写一份。

用法示例(T10-7 之后)::

    from mainspring_coding_tools import build_coding_agent, build_coding_tools

    agent = build_coding_agent(model, tools=build_coding_tools(policy), policy=policy)
    result = await Runner().run(agent, "把 foo 重命名成 bar 并跑测试")

事件面口径(T10-5):core 的 ``RunEvent.type`` 是 Literal 定稿(M5 决议),不新增
事件类型;清单变更经 **既有 ``tool_call`` 事件 + 结构化 payload** 落到事件流,
前端监听该事件即可重建三态进度面板。自己 emit 事件会与 Runner 的
``(step_id, seq)`` 定序打架,那是比「多一种事件」严重得多的协议破坏。
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from mainspring.agent import Agent, StaticSkill
from mainspring.context import ContextPolicy
from mainspring.model import ChatModel
from mainspring.tool import Tool, tool
from mainspring.types import HookVerdict, RunConfig, RunContext, ToolCall, ToolResult

from .files import build_file_tools
from .jobs import build_background_tools
from .payload import base_payload
from .persona import CODING_PERSONA, PERSONA_NAME, PERSONA_VERSION
from .safety import SafetyPolicy
from .search import build_search_tools
from .shell import CommandEngine, CommandPolicy, build_shell_tools
from .web import DEFAULT_SEARCH_BACKEND, build_web_tools

__all__ = [
    "CODING_AGENT_NAME",
    "DEFAULT_INSTRUCTIONS",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_TOKEN_BUDGET",
    "PERSONA_VERSION",
    "TodoBindingHook",
    "TodoBoard",
    "TodoItem",
    "TodoStatus",
    "build_coding_agent",
    "build_coding_tools",
    "build_todo_tools",
    "default_run_config",
]

TodoStatus = Literal["pending", "in_progress", "completed"]
_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("in_progress",),
    "in_progress": ("completed",),
    "completed": (),
}


@dataclass(frozen=True)
class TodoItem:
    """单条任务:id 用会话内递增序号(确定性,不进请求指纹的随机值)。"""

    id: str
    title: str
    status: TodoStatus = "pending"

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "title": self.title, "status": self.status}


@dataclass
class TodoBoard:
    """会话级任务清单:只活在 ``deps`` 里,不进 system / memory / 持久化。

    迁移严格单向 ``pending → in_progress → completed``:跳级与倒退都拒绝,
    避免模型把「还没开始」直接标成「已完成」而面板无从追责。
    """

    items: list[TodoItem] = field(default_factory=list)

    def add(self, title: str) -> TodoItem:
        if not title.strip():
            raise ValueError("任务标题不能为空")
        item = TodoItem(id=f"t{len(self.items) + 1}", title=title)
        self.items.append(item)
        return item

    def transition(self, item_id: str, status: TodoStatus) -> TodoItem:
        for index, item in enumerate(self.items):
            if item.id != item_id:
                continue
            if status not in _TRANSITIONS[item.status]:
                raise ValueError(
                    f"非法状态迁移:{item.id} {item.status} → {status};"
                    "允许 pending → in_progress → completed 单向推进"
                )
            updated = TodoItem(id=item.id, title=item.title, status=status)
            self.items[index] = updated
            return updated
        raise ValueError(f"任务 {item_id} 不存在;请先用 todo_list 查看当前清单")

    def snapshot(self) -> list[dict[str, Any]]:
        return [item.as_dict() for item in self.items]


_CURRENT_BOARD: ContextVar[TodoBoard | None] = ContextVar("mainspring_todo_board", default=None)


def _board_from_deps(deps: Any) -> TodoBoard | None:
    """从 deps 取清单:支持直接传 TodoBoard / 带 .todo 属性的对象 / dict。"""
    if isinstance(deps, TodoBoard):
        return deps
    candidate = getattr(deps, "todo", None)
    if isinstance(candidate, TodoBoard):
        return candidate
    if isinstance(deps, dict):
        todo = deps.get("todo")
        if isinstance(todo, TodoBoard):
            return todo
    return None


class TodoBindingHook:
    """把 deps 里的 TodoBoard 绑到 ContextVar,供同步工具在 to_thread 里读取。

    core 的 ``Tool.execute`` 不向工具传 ctx(只传模型给的参数),而清单必须经
    ``RunContext.deps`` 流转、不进模型上下文。``asyncio.to_thread`` 会复制
    contextvars,board 引用随之进工作线程;board 本身可变,工具里的写回宿主可见。
    每次 pre 都重新绑定(含置 None),避免上一个 run 的清单泄漏到下一个 run。
    """

    name = "todo-binding"

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        _CURRENT_BOARD.set(_board_from_deps(ctx.deps))
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        return None


def _board() -> TodoBoard:
    board = _CURRENT_BOARD.get()
    if board is None:
        raise ValueError(
            "未绑定 TodoBoard:请经 Runner.run(..., deps=board) 注入清单并装配 TodoBindingHook"
        )
    return board


def _todo_payload(
    name: str,
    *,
    event: str,
    changed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """三工具共用一份 payload:全量清单 + 本次变更,前端据此重建三态面板。"""
    items = _board().snapshot()
    projection = "\n".join(f"[{item['status']}] {item['id']} {item['title']}" for item in items)
    return base_payload(
        name,
        event=event,
        changed=changed,
        items=items,
        count=len(items),
        text=projection or "(清单为空)",
    )


def build_todo_tools() -> list[Tool]:
    """产出 todo_add / todo_update / todo_list;清单来源由 deps + Hook 决定。"""

    def todo_add(title: str) -> dict[str, Any]:
        """新增一条会话任务(初始 pending),返回更新后的全量清单。"""
        item = _board().add(title)
        return _todo_payload("todo_add", event="added", changed=item.as_dict())

    def todo_update(id: str, status: TodoStatus) -> dict[str, Any]:
        """推进任务状态;只允许 pending → in_progress → completed 单向迁移。"""
        item = _board().transition(id, status)
        return _todo_payload("todo_update", event="status_changed", changed=item.as_dict())

    def todo_list() -> dict[str, Any]:
        """列出当前会话的全部任务与三态状态。"""
        return _todo_payload("todo_list", event="listed")

    todo_add.__annotations__ = {"title": str, "return": dict[str, Any]}
    todo_update.__annotations__ = {
        "id": str,
        "status": TodoStatus,
        "return": dict[str, Any],
    }
    todo_list.__annotations__ = {"return": dict[str, Any]}
    return [
        tool(
            todo_add,
            name="todo_add",
            description="新增一条本会话的待办任务(初始 pending),返回更新后的全量任务清单。",
            strict=True,
            timeout=10.0,
        ),
        tool(
            todo_update,
            name="todo_update",
            description=(
                "推进任务状态,只允许 pending → in_progress → completed 单向迁移;"
                "非法迁移会被拒绝并返回原因。"
            ),
            strict=True,
            timeout=10.0,
        ),
        tool(
            todo_list,
            name="todo_list",
            description="列出本会话全部任务及三态状态;多步任务开始与收尾时用它对齐进度。",
            strict=True,
            timeout=10.0,
        ),
    ]


CODING_AGENT_NAME = "mainspring-coder"
# instructions 是用户 / 宿主声明位,产品规范不塞这里(见 persona.py 的边界说明);
# 默认给一句最短宿主声明,保持 system 常量区里「宿主意图」与「产品规范」两段可分。
DEFAULT_INSTRUCTIONS = "你是项目仓库里的编码助手,按编码工作规范使用工具完成用户交代的改动。"
# 预算默认档位:CLI 与 server 共用,不各写一份。token_budget 走 Usage.budget_tokens
# 口径(input + output + cache 读写),不是单次调用的 context_window。
DEFAULT_MAX_TURNS = 24
DEFAULT_TOKEN_BUDGET = 120_000


def build_coding_tools(
    policy: SafetyPolicy,
    *,
    engine: CommandEngine | None = None,
    command_policy: CommandPolicy | None = None,
    web_backend: str = DEFAULT_SEARCH_BACKEND,
) -> list[Tool]:
    """编码智能体的标准工具全集(T10-2 ~ T10-5),顺序即模型看到的工具清单顺序。

    **顺序是协议的一部分**:core 的 strict 回放指纹 ``tools_digest`` 对工具名 +
    描述 + 参数 schema 的整份列表取哈希,换顺序、改描述、增删工具都会让
    ``tests/fixtures/coding_tools/coding_agent_replay.json`` 当场变红。重排前先想清楚
    是否要联动重录夹具(见 T10-7 执行记录)。

    引擎由装配层注入:本模块不 import ``mainspring_sandbox``,守住 extras
    independence 契约;不注入时 ``build_shell_tools`` 落 LocalEngine(①防误伤档)。
    后台任务三件套(T15-⑨)紧跟前台 bash:同一引擎、同一审批链,登记表独立。

    ``web_backend``(T23):web_search 后端选型,闭包绑定进工具——不进模型可见
    schema,digest 不受影响;默认 bing(大陆直连可达),yaml ``agent.web`` 段可改。
    """
    return [
        *build_file_tools(policy),
        *build_search_tools(policy),
        *build_web_tools(backend=web_backend),
        *build_shell_tools(policy, engine=engine, command_policy=command_policy),
        *build_background_tools(policy, engine=engine, command_policy=command_policy),
        *build_todo_tools(),
    ]


def build_coding_agent(
    model: ChatModel,
    tools: list[Tool],
    policy: SafetyPolicy,
    *,
    instructions: str = DEFAULT_INSTRUCTIONS,
    max_turns: int = DEFAULT_MAX_TURNS,
    context_policy: ContextPolicy | None = None,
) -> Agent:
    """CLI(T10-8)与 server(T11-1 起)唯一的编码 Agent 装配入口,core 零改动。

    三件事在这里一次做完,宿主不再逐项记「该配哪个 Hook」:

    1. 编码 persona 经 ``StaticSkill`` 进 ``system_sources``(system 常量区,
       享受 keep_system 永不压缩),不写进 ``instructions``、不改 ``Agent`` 本体;
    2. ``policy.build_controls()`` 一次产出行为裁决 Hook(含审批与 todo 绑定)
       与文本两阶段护栏,走 core 既有注册位;
    3. 预算默认档位落在 ``Agent.max_turns``,显式运行预算由 ``default_run_config()``
       提供——声明位与运行位分开,不互相覆盖。

    ``context_policy`` 是上下文压缩的声明位(T3-7):None = 不压缩(既有行为不变);
    装配层要默认开启压缩时传 ``ContextPolicy()``,不必绕过本工厂手改 Agent。
    """
    hooks, guardrails = policy.build_controls()
    return Agent(
        name=CODING_AGENT_NAME,
        instructions=instructions,
        model=model,
        tools=list(tools),
        system_sources=[StaticSkill(name=PERSONA_NAME, text=CODING_PERSONA)],
        hooks=hooks,
        guardrails=guardrails,
        max_turns=max_turns,
        context_policy=context_policy,
    )


def default_run_config() -> RunConfig:
    """显式运行预算:max_turns 与声明位同值,token_budget 给出总配额。

    ``RunConfig`` 是纯预算对象(可随快照落库),不含任何运行时引用;deps 仍由
    Runner 每次重建重注入,不进这里(M10 server 侧同样遵守)。
    """
    return RunConfig(max_turns=DEFAULT_MAX_TURNS, token_budget=DEFAULT_TOKEN_BUDGET)
