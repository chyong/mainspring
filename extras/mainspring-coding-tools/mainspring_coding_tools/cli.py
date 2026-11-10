"""编码智能体终端 REPL(T10-8):只做事件渲染与输入转发,零业务逻辑。

边界是这张卡最重要的事,先写清再写代码:

    examples/coding_cli.py(装配层)   拥有模型方言、SafetyPolicy、sqlite 后端工厂、
                                       backends 注入、工具集、Agent 构造
    cli.py(本模块)                   只持有一个 Runner 与若干回调:读一行 →
                                       转发给 core 的 stream / approve / deny /
                                       resume / shutdown → 把 RunEvent 渲染成 ANSI 文本

因此本模块**不 import 任何方言、任何 session 后端、任何工具实现**,也不自己执行工具、
不自己算审批结论、不自己读写会话库。它连「有哪些可恢复 run」都是问注入的
``list_resumable`` 回调,而不是查库。这样 M10 的 server 换掉渲染层时,装配面一字不改:
同一份 ``build_coding_agent`` + ``Runner`` 就是两端共用的全部逻辑。

渲染只有两个出口:``render_event``(事件 → 文本)与 ``render_pending``(审批卡片 → 文本),
都是纯函数,便于快照测试;``TerminalSink`` 是唯一写屏的地方,它同时覆盖流式 run 与
approve / deny 恢复后发出的事件(后者不进 stream 的 collector,只走 Runner.sink)。
若把渲染塞进 ``async for`` 循环,恢复路径的事件就会凭空消失——这是最容易踩的坑。

终端不引第三方 TUI 库(依赖红线),纯 ANSI 转义;控制台 UTF-8 由装配层显式
``reconfigure``(Windows cp936 中文输出是已知坑位),本模块不碰 sys.stdout。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from mainspring.agent import Agent
from mainspring.runner import Runner
from mainspring.types import RunEvent, ToolCall

from .coding import TodoBoard, default_run_config
from .files import preview_diff_payload
from .safety import SafetyPolicy

__all__ = ["CoderREPL", "TerminalSink", "render_event", "render_pending"]

_RESET = "\x1b[0m"
_DIM = "\x1b[2m"
_RED = "\x1b[31m"
_GREEN = "\x1b[32m"
_YELLOW = "\x1b[33m"
_CYAN = "\x1b[36m"

_COMMANDS = ("/new 新会话   /resume [run_id] 恢复中断的运行   /model <name> 切换模型   /quit 退出",)


def _paint(text: str, color: str, *, ansi: bool) -> str:
    return f"{color}{text}{_RESET}" if ansi else text


def _tool_result_payload(event: RunEvent) -> dict[str, Any] | None:
    """从 tool_call 事件的 content 还原结构化 payload;非 JSON 结果返回 None。"""
    result = event.payload.get("result")
    if not isinstance(result, dict):
        return None
    content = result.get("content")
    if not isinstance(content, str):
        return None
    body = content.strip()
    if body.startswith("<tool_result>") and body.endswith("</tool_result>"):
        body = body[len("<tool_result>") : -len("</tool_result>")].strip()
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def render_event(event: RunEvent, *, ansi: bool = True) -> str | None:
    """RunEvent → 一行(或一段)终端文本;纯函数,无 IO、无状态。

    流式文本逐片段原样吐出(不加换行),其余事件带前缀与换行;返回 None = 该类型静默。
    """
    payload = event.payload
    kind = event.type
    if kind == "llm_delta":
        delta = payload.get("delta")
        if not isinstance(delta, dict):
            return None
        if delta.get("type") == "text":
            return str(delta.get("text", ""))
        if delta.get("type") == "thinking":
            return _paint(str(delta.get("thinking", "")), _DIM, ansi=ansi)
        return None
    if kind == "run_started":
        return _paint(
            f"\n[run {event.run_id}] {payload.get('agent_name', '')} 开始\n", _DIM, ansi=ansi
        )
    if kind == "tool_call":
        name = payload.get("name", "?")
        raw_result = payload.get("result")
        result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        flag = "错误" if result.get("is_error") else "完成"
        color = _RED if result.get("is_error") else _CYAN
        lines = [_paint(f"\n[tool] {name} · {flag}", color, ansi=ansi)]
        structured = _tool_result_payload(event)
        if structured is not None:
            diff = structured.get("unified_diff")
            if isinstance(diff, str) and diff:
                lines.append(diff)
            elif "exit_code" in structured:
                lines.append(
                    f"exit_code={structured['exit_code']} "
                    f"timed_out={structured.get('timed_out', False)}"
                )
            elif "items" in structured:
                lines.append(str(structured.get("text", "")))
            elif "matches" in structured:
                lines.append(f"命中 {structured.get('count', 0)} 处")
        return "\n".join(lines) + "\n"
    if kind == "hook":
        verdict = payload.get("verdict")
        if verdict in {"deny", "require_approval"}:
            return _paint(
                f"\n[hook {payload.get('hook_name', '')}] {verdict}: {payload.get('reason', '')}\n",
                _YELLOW,
                ansi=ansi,
            )
        return None
    if kind == "approval_pending":
        return _paint(
            f"\n[审批] 调用 {payload.get('call_id')} 挂起:{payload.get('reason', '')}\n",
            _YELLOW,
            ansi=ansi,
        )
    if kind == "approval_resolved":
        decision = payload.get("decision")
        color = _GREEN if decision == "approve" else _RED
        return _paint(f"\n[审批] {decision} · {payload.get('call_id')}\n", color, ansi=ansi)
    if kind == "run_finished":
        usage = payload.get("total_usage") or {}
        return _paint(
            f"\n[完成] {payload.get('finish_reason', '')} "
            f"tokens={usage.get('input_tokens', 0)}+{usage.get('output_tokens', 0)}\n",
            _GREEN,
            ansi=ansi,
        )
    if kind == "run_failed":
        detail = f"{payload.get('exception_type', '')}: {payload.get('message_redacted', '')}"
        return _paint(f"\n[失败] {detail}\n", _RED, ansi=ansi)
    return None


def render_pending(call: ToolCall, preview: dict[str, Any], *, ansi: bool = True) -> str:
    """审批卡片:调用名 + 参数 + 只读 diff 预览,人在 y/n 之前看到的就是批准后会发生的事。"""
    lines = [_paint(f"┌─ 待审批 {call.name} ──────────────────────", _YELLOW, ansi=ansi)]
    lines.append(f"│ call_id: {call.id}")
    if preview.get("path"):
        lines.append(f"│ 路径: {preview['path']}")
    if preview.get("command"):
        lines.append(f"│ 命令: {preview['command']}")
    if preview.get("reason"):
        lines.append(f"│ 提示: {preview['reason']}")
    diff = preview.get("unified_diff")
    if isinstance(diff, str) and diff:
        for line in diff.splitlines():
            lines.append(f"│ {line}")
    else:
        for line in str(preview.get("text", call.arguments)).splitlines():
            lines.append(f"│ {line}")
    lines.append(_paint("└──────────────────────────────────────────", _YELLOW, ansi=ansi))
    return "\n".join(lines) + "\n"


class TerminalSink:
    """唯一写屏出口:Runner.sink 上的每个事件都过 render_event。

    approve / deny / resume 恢复出的事件同样走这里——它们不进 stream 的 collector。
    """

    def __init__(self, write: Callable[[str], None], *, ansi: bool = True) -> None:
        self._write = write
        self._ansi = ansi

    async def emit(self, event: RunEvent) -> None:
        text = render_event(event, ansi=self._ansi)
        if text:
            self._write(text)


class CoderREPL:
    """输入循环:命令分发与 core API 转发,不含模型 / 工具 / 后端知识。"""

    def __init__(
        self,
        *,
        runner: Runner,
        agent_for: Callable[[str], Agent],
        model_name: str,
        policy: SafetyPolicy,
        write: Callable[[str], None],
        read_line: Callable[[str], Awaitable[str]],
        list_resumable: Callable[[], Awaitable[Sequence[str]]] | None = None,
        ansi: bool = True,
        session_id: str = "coding",
    ) -> None:
        self._runner = runner
        self._agent_for = agent_for
        self._model_name = model_name
        self._policy = policy
        self._write = write
        self._read_line = read_line
        self._list_resumable = list_resumable
        self._ansi = ansi
        self._session_id = session_id
        self._session_seq = 1
        self._board = TodoBoard()
        self._last_run_id = ""
        self._agent = agent_for(model_name)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def last_run_id(self) -> str:
        return self._last_run_id

    def _prompt(self) -> str:
        return _paint(f"[{self._model_name}] {self._session_id}> ", _CYAN, ansi=self._ansi)

    async def run(self) -> int:
        """主循环;返回退出码。Ctrl+C 经 core 的取消收口落库,重连用 /resume。"""
        self._write(
            _paint(
                "mainspring-coder · 输入 /help 看命令,Ctrl+C 中断并落库\n", _DIM, ansi=self._ansi
            )
        )
        while True:
            try:
                line = await self._read_line(self._prompt())
            except (KeyboardInterrupt, EOFError):
                return await self._interrupt()
            text = line.strip()
            if not text:
                continue
            if text.startswith("/"):
                if await self._command(text):
                    return 0
                continue
            try:
                await self._turn(text)
            except (KeyboardInterrupt, EOFError):
                return await self._interrupt()

    async def _interrupt(self) -> int:
        """Ctrl+C:显式补一次优雅停机落库,再由 core 的取消路径收口为 cancelled 快照。"""
        count = await self._runner.shutdown()
        self._write(
            _paint(
                f"\n已中断:落库 {count} 个在途快照;重启后用 /resume 恢复 {self._last_run_id}\n",
                _YELLOW,
                ansi=self._ansi,
            )
        )
        return 130

    async def _command(self, text: str) -> bool:
        """返回 True 表示退出 REPL。命令只改本层状态或转发 core API。"""
        head, _, arg = text.partition(" ")
        arg = arg.strip()
        if head == "/quit":
            return True
        if head == "/help":
            self._write("\n".join(_COMMANDS) + "\n")
            return False
        if head == "/new":
            self._session_seq += 1
            self._session_id = f"coding-{self._session_seq}"
            self._board = TodoBoard()
            self._write(_paint(f"新会话 {self._session_id}\n", _DIM, ansi=self._ansi))
            return False
        if head == "/model":
            if not arg:
                self._write("用法: /model <模型名>\n")
                return False
            self._agent = self._agent_for(arg)
            self._model_name = arg
            self._write(_paint(f"模型切换为 {arg}\n", _DIM, ansi=self._ansi))
            return False
        if head == "/resume":
            await self._resume(arg)
            return False
        self._write(f"未知命令 {head};输入 /help 看命令\n")
        return False

    async def _resume(self, arg: str) -> None:
        run_id = arg
        if not run_id:
            candidates = await self._list_resumable() if self._list_resumable else []
            run_id = candidates[-1] if candidates else self._last_run_id
        if not run_id:
            self._write("没有可恢复的 run;用法: /resume <run_id>\n")
            return
        self._write(_paint(f"恢复 {run_id}\n", _DIM, ansi=self._ansi))
        await self._runner.resume(run_id, self._agent, deps=self._board)
        self._last_run_id = run_id

    async def _turn(self, text: str) -> None:
        """一轮对话:消费 stream 事件取 run_id,再进入审批裁决循环。

        渲染一律由 TerminalSink 负责(包括恢复路径),这里绝不重复打印事件。
        """
        session = self._runner.session(self._session_id)
        saw_approval = False
        async for event in self._runner.stream(
            self._agent,
            text,
            session=session,
            deps=self._board,
            cfg=default_run_config(),
        ):
            self._last_run_id = event.run_id
            if event.type == "approval_pending":
                saw_approval = True
        # 正常结束的 run 没有挂起快照(checkpoint 里本就 Nothing to load),只有真见过
        # approval_pending 才进裁决循环;否则每轮都会误报「挂起快照不可读」——
        # 本机 Ollama 实跑里这条噪音刷了 6 次,是真机才暴露的形态。
        if saw_approval:
            await self._resolve_approvals(self._last_run_id)

    async def _resolve_approvals(self, run_id: str) -> None:
        """循环裁决,直到快照里再无待审批调用。

        **真机冒烟揪出的根因(T10-8)**:``approve`` / ``deny`` 不是「一次裁决就收工」——
        最后一个 pending 被裁定后 core 会 ``_resume_snapshot`` 续跑,模型完全可能再调一次
        写 / 执行工具而**二次挂起**。若只处理 stream 结束时那一批 pending 就返回,run 会停在
        pending、Session 保持 active;用户下一句话开新 run 时 ``session.begin_run()``
        直接抛 ``SessionBusy``(本机 Ollama 实跑复现:改完文件再跑 bash 验证时撞上)。
        因此每轮裁决后重新读快照,以 **checkpoint 的 pending 集合为权威**而不是以
        stream 里见过的 call_id 为准;``seen`` 只防同一 call_id 被重复裁决。
        """
        seen: set[str] = set()
        while True:
            snapshot = await self._runner.checkpoint.load_run(run_id)
            if snapshot is None:
                self._write("挂起快照不可读,无法展示审批卡片\n")
                return
            fresh = [item for item in snapshot.pending if item.call.id not in seen]
            if not fresh:
                return
            for pending in fresh:
                seen.add(pending.call.id)
                preview = preview_diff_payload(self._policy, pending.call)
                self._write(render_pending(pending.call, preview, ansi=self._ansi))
                answer = await self._read_line("批准? [y/N] ")
                if answer.strip().lower() in {"y", "yes"}:
                    await self._runner.approve(
                        run_id, pending.call.id, self._agent, deps=self._board
                    )
                else:
                    await self._runner.deny(
                        run_id,
                        pending.call.id,
                        self._agent,
                        deps=self._board,
                        reason="用户在终端拒绝,请改走别的方案",
                    )
