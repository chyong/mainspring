"""文件读 / 写工具(T10-2 的 read_file、T10-3 的 write_file / edit_file)。

设计不变量:

- **路径一律先过 SafetyPolicy**:项目根白名单 + ``Path.resolve()`` 消解 ``..`` /
  符号链接 / 绝对路径,根外一律拒绝;路径校验不是工具各自的可选步骤。
- **UTF-8 显式声明**:``read_text(encoding="utf-8")`` / ``write_text(encoding="utf-8")``,
  Windows 中文路径与中文内容都是验收项,不靠系统 locale 碰运气。
- **read_file 输出结构化**::

      {"path": "core/runner.py", "lines": [{"n": 1, "text": "..."}],
       "start_line": 1, "end_line": 80, "total_lines": 1503, "truncated": true}

  ``LINE→内容`` 只是给人看的文本投影;大文件截断必须带 ``truncated`` 标志,
  不能悄悄丢行。
- **write / edit 产出 diff payload**:改动前后全文 + unified diff 文本 + 涉及文件,
  冻结格式(``payload_version``)后 M11 前端直接消费,不允许前端自行 diff 计算。
- **edit 优先于整文件重写**:``old_string`` 不唯一即拒绝并要求附更多上下文,
  ``replace_all`` 显式开启才批量替换;编码 persona 提示词配套引导(T10-7)。
- 错误路径(文件不存在 / 只读 / 路径越界 / old_string 歧义)一律由 core 工具执行
  管道收口成 ``is_error=True`` 的 ToolResult,不向 run 抛异常。

装配形态:**工厂注入策略**,不给模型传 root 参数——根目录是宿主的安全边界,
一旦进 schema 就等于把它交给模型决定。``@tool`` 需要真实类型注解生成 schema,
而闭包函数在 ``from __future__ import annotations`` 下拿到的是字符串,故工厂内
显式还原 ``__annotations__``(与 M7 ``@sandboxed`` 同类问题的同款解法)。

用法示例::

    from mainspring_coding_tools.files import build_file_tools

    tools = build_file_tools(SafetyPolicy(Path.cwd()))
    agent = Agent(..., tools=tools)
"""

from __future__ import annotations

import difflib
import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mainspring.tool import Tool, tool
from mainspring.types import ToolCall

from .payload import base_payload
from .safety import SafetyPolicy

__all__ = [
    "build_file_tools",
    "build_read_file_tools",
    "build_write_tools",
    "edit_payload",
    "preview_diff_payload",
    "read_file_payload",
    "write_payload",
]

_DEFAULT_MAX_LINES = 2000
# 单次读取的 payload 预算(T22),按**序列化后**的字符数估算而不是投影长度:
# read_file 的 payload 里 text(给人读的投影)与 lines(给前端的结构化数据)是同一份
# 内容的两份拷贝,JSON 序列化后约为投影的 2 倍。只按投影截断会踩坑——实测
# 投影 12000 字符的 payload 序列化后 26919,超过 core 的 tool_result_max_chars
# 后被头尾截断,续读提示正好落在被砍的中间段,模型于是以为「文件没有内容了」。
# 所以每行按 2*len+40(text + lines 的 JSON 骨架)计费,预算必须 ≤ 部署侧
# `agent.context.tool_result_max_chars`(mainspring.yaml 默认 20000)。
_DEFAULT_MAX_PAYLOAD_CHARS = 16000


def _bounded_slice(
    window: Sequence[str], max_lines: int, max_payload_chars: int
) -> tuple[list[str], bool]:
    """行数与 payload 预算双上限,取更严的一个;返回(保留下来的行, 是否截断)。

    每行按 ``2*len+40`` 计费:text 投影一份、lines 里的 JSON 一份,再加 ``{"n": 1, "text": ""}``
    的骨架开销。允许单行超预算时仍保留该行——宁可给一行超长内容,也不返回空段落
    让模型以为文件是空的。
    """
    cap = max(1, max_lines)
    kept: list[str] = []
    used = 0
    for text in window:
        if len(kept) >= cap:
            break
        cost = 2 * len(text) + 40
        if kept and used + cost > max_payload_chars:
            break
        kept.append(text)
        used += cost
    return kept, len(kept) < len(window)


def read_file_payload(
    policy: SafetyPolicy,
    *,
    path: str,
    start_line: int = 1,
    end_line: int = 0,
    max_lines: int = _DEFAULT_MAX_LINES,
    max_payload_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS,
) -> dict[str, Any]:
    """read_file 的纯逻辑:给定策略与参数产出结构化 payload,便于直接做快照测试。

    参数用哨兵值而不是 ``int | None``:后者在 JSON Schema 里是 anyOf,
    各家 strict 模式对 nullable 的处理不一致(有些要求 ``type: ["integer","null"]``),
    哨兵 ``0`` 表示「读到末尾」把 schema 保持成纯标量,跨厂商零分歧。

    截断时 payload 带 ``next_start_line``,文本投影末尾追加一句续读指令——
    模型不必自己推算下一段从哪开始,也不会把「只读了前一半」当成全文。
    """
    if start_line < 1:
        raise ValueError(
            f"start_line 必须从 1 开始(首行是 1;要从头读就传 start_line=1),收到 {start_line}"
        )
    if max_lines < 1:
        raise ValueError(f"max_lines 必须为正,收到 {max_lines}")
    if max_payload_chars < 1:
        raise ValueError(f"max_payload_chars 必须为正,收到 {max_payload_chars}")
    target = policy.resolve(path)
    if not target.is_file():
        raise ValueError(f"文件不存在或不是普通文件:{path}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    start = start_line
    end = total if end_line <= 0 else min(end_line, total)
    if end < start:
        # 空文件 / 起始行超出文件末尾:返回空窗口而不是报错,模型据此自行判断
        end = start - 1
    window = lines[start - 1 : end]
    limited, truncated = _bounded_slice(window, max_lines, max_payload_chars)
    entries = [{"n": start + index, "text": text} for index, text in enumerate(limited)]
    projection = "\n".join(f"{entry['n']}→{entry['text']}" for entry in entries)
    last_line = start + len(entries) - 1 if entries else start
    next_start_line = last_line + 1 if truncated else None
    relative = policy.relative(target)
    if next_start_line is not None:
        remaining = total - last_line
        projection += (
            f"\n[本段只读到第 {last_line} 行,共 {total} 行,还有 {remaining} 行未读。"
            f'必须继续调用 read_file(path="{relative}", start_line={next_start_line}) '
            f"读完剩余内容;全文读完之前不要下结论。]"
        )
    return base_payload(
        "read_file",
        path=relative,
        encoding="utf-8",
        start_line=start,
        end_line=last_line,
        total_lines=total,
        truncated=truncated,
        next_start_line=next_start_line,
        lines=entries,
        text=projection,
    )


def _read_utf8(target: Path) -> str:
    """读已有文件:通用换行归一成 LF,让 diff 只显示真实改动行(工具统一 LF 口径)。"""
    return target.read_text(encoding="utf-8")


def _write_utf8(target: Path, text: str) -> None:
    """写文件:UTF-8 + 显式 LF,自动建父目录;Windows 不把 \\n 悄悄变成 \\r\\n。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _unified_diff(relative: str, before: str, after: str) -> str:
    """生成 git 风格 unified diff 文本;lineterm="" 让 join 不产生多余空行。"""
    return "\n".join(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
            lineterm="",
        )
    )


def _diff_payload(
    name: str,
    relative: str,
    before: str,
    after: str,
    *,
    created: bool,
    replacements: int,
) -> dict[str, Any]:
    """write / edit 共用同一份 diff payload(T12-2 前冻结,前端直接消费)。

    ``files`` 是涉及文件列表(当前单文件,留成列表是为了将来批量写不用改协议);
    ``before`` / ``after`` 是改动前后全文,``unified_diff`` 是投影兼高亮数据源。
    """
    diff = _unified_diff(relative, before, after)
    return base_payload(
        name,
        path=relative,
        files=[relative],
        before=before,
        after=after,
        unified_diff=diff,
        created=created,
        replacements=replacements,
        text=diff or "(无改动)",
    )


def write_payload(policy: SafetyPolicy, *, path: str, content: str) -> dict[str, Any]:
    """write_file 纯逻辑:整文件写入 + diff payload;新文件自动建父目录。"""
    target = policy.resolve(path)
    created = not target.exists()
    if target.exists() and not os.access(target, os.W_OK):
        raise PermissionError(f"文件只读,拒绝写入:{path}")
    before = "" if created else _read_utf8(target)
    _write_utf8(target, content)
    return _diff_payload(
        "write_file",
        policy.relative(target),
        before,
        content,
        created=created,
        replacements=1,
    )


def edit_payload(
    policy: SafetyPolicy,
    *,
    path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
) -> dict[str, Any]:
    """edit_file 纯逻辑:精确字符串替换 + diff payload,对齐 Claude Code 的 edit 语义。

    ``old_string`` 不唯一即拒绝并要求附更多上下文——静默替换第一个命中会把
    「模型以为改的是 A 处、实际改了 B 处」变成不可发现的错误。
    """
    if not old_string:
        raise ValueError("old_string 不能为空:请给出要替换的精确文本")
    target = policy.resolve(path)
    if not target.is_file():
        raise ValueError(f"文件不存在或不是普通文件:{path}")
    if not os.access(target, os.W_OK):
        raise PermissionError(f"文件只读,拒绝编辑:{path}")
    before = _read_utf8(target)
    count = before.count(old_string)
    if count == 0:
        raise ValueError(f"old_string 未在 {path} 中找到:请先用 read_file 确认原文")
    if count > 1 and not replace_all:
        raise ValueError(
            f"old_string 在 {path} 中出现 {count} 次,不唯一;"
            "请附更多上下文使其唯一,或显式 replace_all=True 批量替换"
        )
    after = (
        before.replace(old_string, new_string)
        if replace_all
        else before.replace(old_string, new_string, 1)
    )
    _write_utf8(target, after)
    return _diff_payload(
        "edit_file",
        policy.relative(target),
        before,
        after,
        created=False,
        replacements=count if replace_all else 1,
    )


def build_read_file_tools(policy: SafetyPolicy) -> list[Tool]:
    """只读文件工具(T10-2 的 read_file)。"""

    def read_file(
        path: str,
        start_line: int = 1,
        end_line: int = 0,
        max_lines: int = _DEFAULT_MAX_LINES,
    ) -> dict[str, Any]:
        """读取项目内文本文件的指定行范围,返回带行号的结构化内容;大文件自动截断。"""
        return read_file_payload(
            policy,
            path=path,
            start_line=start_line,
            end_line=end_line,
            max_lines=max_lines,
        )

    read_file.__annotations__ = {
        "path": str,
        "start_line": int,
        "end_line": int,
        "max_lines": int,
        "return": dict[str, Any],
    }
    return [
        tool(
            read_file,
            name="read_file",
            description=(
                "读取项目内文本文件的指定行范围,返回带行号的结构化内容与可读投影;"
                "start_line 从 1 开始(首行是 1,从头读就传 start_line=1,不要传 0);"
                "end_line=0 表示读到文件末尾;单次输出按行数与字符双上限截断,"
                "截断时置 truncated 并给出 next_start_line——大文件按它逐段读完即可,"
                "不要试图一次读完整个文件。路径必须相对项目根。"
            ),
            strict=True,
            timeout=15.0,
        )
    ]


def build_write_tools(policy: SafetyPolicy) -> list[Tool]:
    """写类工具(T10-3):write_file / edit_file,均产出结构化 diff payload。

    审批不在这里实现:工具只负责「怎么改」,「该不该改」由 ``ApprovalHook`` 经
    core 的 HITL 挂起点裁决(M1 红线:循环体冻结,不改 Runner)。
    """

    def write_file(path: str, content: str) -> dict[str, Any]:
        """整文件写入项目内文本文件(自动建父目录),返回改动前后与 unified diff。"""
        return write_payload(policy, path=path, content=content)

    def edit_file(
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> dict[str, Any]:
        """精确字符串替换;old_string 不唯一时拒绝并要求附更多上下文或显式 replace_all。"""
        return edit_payload(
            policy,
            path=path,
            old_string=old_string,
            new_string=new_string,
            replace_all=replace_all,
        )

    write_file.__annotations__ = {"path": str, "content": str, "return": dict[str, Any]}
    edit_file.__annotations__ = {
        "path": str,
        "old_string": str,
        "new_string": str,
        "replace_all": bool,
        "return": dict[str, Any],
    }
    return [
        tool(
            write_file,
            name="write_file",
            description=(
                "整文件写入项目内文本文件(自动建父目录),返回改动前后全文与 unified diff;"
                "大改动优先用 edit_file 做精确替换。路径必须相对项目根。"
            ),
            strict=True,
            timeout=15.0,
        ),
        tool(
            edit_file,
            name="edit_file",
            description=(
                "按精确字符串替换修改文件,返回改动前后全文与 unified diff;"
                "old_string 不唯一会拒绝并要求附更多上下文,replace_all=True 才批量替换。"
                "路径必须相对项目根。"
            ),
            strict=True,
            timeout=15.0,
        ),
    ]


def build_file_tools(policy: SafetyPolicy) -> list[Tool]:
    """全部文件类工具:read_file / write_file / edit_file(共用同一份策略)。"""
    return [*build_read_file_tools(policy), *build_write_tools(policy)]


def preview_diff_payload(policy: SafetyPolicy, call: ToolCall) -> dict[str, Any]:
    """审批卡片用的**只读** diff 预览(T10-8):算出改动后长什么样,绝不落盘。

    与 ``write_payload`` / ``edit_payload`` 共用 ``_diff_payload``,所以终端预览与
    approve 之后真正产出的 diff payload 形状一致——人在 y/n 之前看到的,就是批准
    之后会发生的。预览失败(路径越界 / 文件不存在 / old_string 未命中)不抛异常,
    回填 ``previewable=False`` + 原因:审批交互不能因为展示层炸掉而卡死。

    命令类工具没有文件 diff,返回 ``command`` 原文供人审阅,不伪造 diff。
    """
    try:
        args = json.loads(call.arguments or "{}")
    except (ValueError, TypeError):
        args = {}
    if call.name == "bash":
        return base_payload(
            call.name,
            kind="preview",
            previewable=False,
            reason="命令执行没有文件 diff,请直接审阅命令原文",
            command=str(args.get("command", "")),
            unified_diff="",
            text=f"$ {args.get('command', '')}",
        )
    if call.name not in {"write_file", "edit_file"}:
        return base_payload(
            call.name,
            kind="preview",
            previewable=False,
            reason=f"{call.name} 不改动文件,无需 diff 预览",
            unified_diff="",
            text=call.arguments,
        )

    try:
        target = policy.resolve(str(args.get("path", "")))
    except (ValueError, OSError) as exc:  # 预览是展示层:策略异常只影响展示,裁决权仍在 Hook
        return base_payload(
            call.name,
            kind="preview",
            previewable=False,
            reason=f"路径预览失败:{exc}",
            unified_diff="",
            text=call.arguments,
        )
    before = "" if not target.is_file() else _read_utf8(target)
    if call.name == "write_file":
        after = str(args.get("content", ""))
        replacements = 1
    else:
        old = str(args.get("old_string", ""))
        new = str(args.get("new_string", ""))
        count = before.count(old) if old else 0
        if count == 0:
            return base_payload(
                call.name,
                kind="preview",
                path=policy.relative(target),
                previewable=False,
                reason="old_string 未命中当前文件,预览不可用(工具执行时也会拒绝)",
                unified_diff="",
                text=call.arguments,
            )
        after = before.replace(old, new) if args.get("replace_all") else before.replace(old, new, 1)
        replacements = count if args.get("replace_all") else 1
    return {
        **_diff_payload(
            call.name,
            policy.relative(target),
            before,
            after,
            created=not target.exists(),
            replacements=replacements,
        ),
        "kind": "preview",
        "previewable": True,
        "reason": None,
    }
