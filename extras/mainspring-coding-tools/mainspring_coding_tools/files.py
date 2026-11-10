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

from typing import Any

from mainspring.tool import Tool, tool

from .payload import base_payload, truncated_slice
from .safety import SafetyPolicy

__all__ = ["build_file_tools", "read_file_payload"]

_DEFAULT_MAX_LINES = 2000


def read_file_payload(
    policy: SafetyPolicy,
    *,
    path: str,
    start_line: int = 1,
    end_line: int = 0,
    max_lines: int = _DEFAULT_MAX_LINES,
) -> dict[str, Any]:
    """read_file 的纯逻辑:给定策略与参数产出结构化 payload,便于直接做快照测试。

    参数用哨兵值而不是 ``int | None``:后者在 JSON Schema 里是 anyOf,
    各家 strict 模式对 nullable 的处理不一致(有些要求 ``type: ["integer","null"]``),
    哨兵 ``0`` 表示「读到末尾」把 schema 保持成纯标量,跨厂商零分歧。
    """
    if start_line < 1:
        raise ValueError(f"start_line 必须从 1 开始,收到 {start_line}")
    if max_lines < 1:
        raise ValueError(f"max_lines 必须为正,收到 {max_lines}")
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
    limited, truncated = truncated_slice(window, max_lines)
    entries = [{"n": start + index, "text": text} for index, text in enumerate(limited)]
    projection = "\n".join(f"{entry['n']}→{entry['text']}" for entry in entries)
    return base_payload(
        "read_file",
        path=policy.relative(target),
        encoding="utf-8",
        start_line=start,
        end_line=start + len(entries) - 1 if entries else start,
        total_lines=total,
        truncated=truncated,
        lines=entries,
        text=projection,
    )


def build_file_tools(policy: SafetyPolicy) -> list[Tool]:
    """产出文件类工具(T10-2 只有 read_file;T10-3 在此追加 write / edit)。

    工具名 / 描述进请求指纹(录制回放 strict 比对工具名+描述+schema),改动须重录夹具。
    """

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
                "end_line=0 表示读到文件末尾;大文件按 max_lines 截断并标记 truncated。"
                "路径必须相对项目根。"
            ),
            strict=True,
            timeout=15.0,
        )
    ]
