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

from mainspring.tool import Tool, tool
from mainspring.types import HookVerdict, RunContext, ToolCall, ToolResult

from .payload import base_payload

__all__ = [
    "TodoBindingHook",
    "TodoBoard",
    "TodoItem",
    "TodoStatus",
    "build_todo_tools",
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
    if isinstance(deps, dict) and isinstance(deps.get("todo"), TodoBoard):
        return deps["todo"]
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
