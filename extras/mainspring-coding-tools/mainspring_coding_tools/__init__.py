"""mainspring-coding-tools:编码智能体工具外挂(M9,ADR-002 同款「能力走外挂」)。

core 提供「能不能跑 / 该不该跑」(Runner + Hook + Guardrail + HITL),本外挂提供
「拿什么干活」:一组可直接进 ``Agent.tools`` 的编码工具 + 一个可配置的安全总闸。
core 零改动,外挂可整体卸载;与既有 extras 同规格(workspace 成员 / import-linter
登记 / 显式装配),不新增第三方运行时依赖,工具实现全 stdlib。

模块归属(T10-1 定骨架,后续卡逐格填实现):

    files.py    读 / 写工具:read_file、write_file、edit_file(T10-2 / T10-3)
    search.py   只读检索:glob、grep(T10-2)
    web.py      出网工具:web_search、web_fetch(stdlib urllib + SSRF 防线,T15-⑥)
    shell.py    命令执行:bash,沙箱引擎经装配层注入(T10-4)
    jobs.py     后台任务:bash_bg / job_status / job_kill(T15-⑨)
    coding.py   todo 任务清单工具 + 编码 Agent 装配工厂(T10-5 / T10-7)
    safety.py   SafetyPolicy:项目根白名单 / 危险命令表 / 审批默认值(T10-6)
    payload.py  结构化 payload 契约:版本号 / 基类 / 截断标志(T10-2 起)

三条设计不变量(先定死,后补必返工):

1. **工具结果一律结构化 payload**:路径、命中列表、unified diff、退出码、截断标志
   都是一等数据;文本只是投影。M11 前端的 diff / 卡片渲染直接消费它,禁止用裸
   print 文本约定当接口。``@tool`` 会把 dict / BaseModel 序列化成 JSON 文本回填,
   所以 payload 的形状就是跨进程协议,改格式必须联动前端评审。
2. **写 / 执行默认 require_approval**:不另起审批机制,直接经 core 的
   ``Hook.pre_tool_use`` 三态裁决 + Runner 的 pending 快照;读类默认放行,
   开关可经 yaml 配置。任何安全组件异常一律降级 deny(fail-closed)。
3. **沙箱 / 记忆等外挂不互 import**:import-linter 的 independence 契约禁止
   extras 之间产生依赖箭头,需要复用 M7~M8 沙箱资产时走**装配层注入**
   (同 core.config.backends 的间接装配口径),由 CLI / server 把引擎实例送进来。

用法示例(T10-7 起:CLI 与 server 共用一处装配)::

    from mainspring_coding_tools import (
        SafetyPolicy, build_coding_agent, build_coding_tools, default_run_config,
    )

    policy = SafetyPolicy(Path.cwd())
    agent = build_coding_agent(model, tools=build_coding_tools(policy), policy=policy)
    result = await Runner().run(agent, "把 foo 重命名成 bar 并跑测试", cfg=default_run_config())
"""

from __future__ import annotations

from pathlib import Path

from mainspring.tool import Tool

from .cli import CoderREPL, TerminalSink, render_event, render_pending
from .coding import (
    CODING_AGENT_NAME,
    DEFAULT_INSTRUCTIONS,
    DEFAULT_MAX_TURNS,
    DEFAULT_TOKEN_BUDGET,
    TodoBindingHook,
    TodoBoard,
    TodoItem,
    TodoStatus,
    build_coding_agent,
    build_coding_tools,
    build_todo_tools,
    default_run_config,
)
from .files import (
    build_file_tools,
    build_read_file_tools,
    build_write_tools,
    preview_diff_payload,
)
from .jobs import JobManager, build_background_tools
from .payload import PAYLOAD_VERSION
from .persona import CODING_PERSONA, PERSONA_NAME, PERSONA_VERSION
from .safety import (
    COMMAND_TOOLS,
    CONTROL_TOOLS,
    ApprovalHook,
    CommandSafetyHook,
    SafetyHook,
    SafetyPolicy,
    SafetyTextGuardrail,
    UnsafeCommand,
    UnsafePath,
    check_command,
)
from .search import build_search_tools
from .shell import CommandEngine, CommandPolicy, LocalEngine, build_shell_tools, run_command
from .web import (
    DEFAULT_FETCH_MAX_CHARS,
    DEFAULT_SEARCH_BACKEND,
    build_web_tools,
    web_fetch_payload,
    web_search_payload,
)

__all__ = [
    "CODING_AGENT_NAME",
    "CODING_PERSONA",
    "COMMAND_TOOLS",
    "CONTROL_TOOLS",
    "DEFAULT_FETCH_MAX_CHARS",
    "DEFAULT_INSTRUCTIONS",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_SEARCH_BACKEND",
    "DEFAULT_TOKEN_BUDGET",
    "PAYLOAD_VERSION",
    "PERSONA_NAME",
    "PERSONA_VERSION",
    "ApprovalHook",
    "CoderREPL",
    "CommandEngine",
    "CommandPolicy",
    "CommandSafetyHook",
    "JobManager",
    "LocalEngine",
    "SafetyHook",
    "SafetyPolicy",
    "SafetyTextGuardrail",
    "TerminalSink",
    "TodoBindingHook",
    "TodoBoard",
    "TodoItem",
    "TodoStatus",
    "UnsafeCommand",
    "UnsafePath",
    "build_background_tools",
    "build_coding_agent",
    "build_coding_tools",
    "build_file_tools",
    "build_read_file_tools",
    "build_read_tools",
    "build_search_tools",
    "build_shell_tools",
    "build_todo_tools",
    "build_web_tools",
    "build_write_tools",
    "check_command",
    "default_run_config",
    "preview_diff_payload",
    "render_event",
    "render_pending",
    "run_command",
    "web_fetch_payload",
    "web_search_payload",
]


def build_read_tools(root: Path | str | SafetyPolicy | None = None) -> list[Tool]:
    """只读工具组(T10-2):read_file / glob / grep,共用一份 SafetyPolicy。

    传 SafetyPolicy 时直接复用(写工具、执行工具将共用同一份策略对象);
    传路径或 None 时按该目录 / 当前工作目录构造。装配层只需造一次策略。
    """
    policy = root if isinstance(root, SafetyPolicy) else SafetyPolicy(Path(root or Path.cwd()))
    return [*build_read_file_tools(policy), *build_search_tools(policy)]
