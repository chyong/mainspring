"""只读检索工具(T10-2 的 glob / grep)。

设计不变量:

- **纯 Python 实现,零第三方依赖**:glob 走 ``pathlib`` 模式匹配、grep 走 ``re``
  + 逐行扫描;``rg`` 属 M12 之后的可选性能增强,不进默认路径(依赖红线 +
  跨平台一致性)。
- **结构化 payload**:glob 返回按修改时间排序的路径列表(带 ``truncated`` 标志),
  grep 返回 ``files_with_matches`` / ``content`` / ``count`` 三模式的命中列表
  (路径 + 行号 + 行文本 + 截断标志);文本表格只是投影。
- **路径先过 SafetyPolicy**:项目根外的路径与 glob 逃逸一律拒绝,
  符号链接指向根外时按解析后的真实路径判定;遍历跳过构建产物目录。
- **错误回填而非抛错**:非法正则、不存在的根目录、二进制文件跳过等统一走
  ``is_error=True`` 的 ToolResult,让模型读到可自愈的原因后改参数重试。
- 扫描结果上限可配置,防止一次 grep 把整个上下文窗口吃光(与 core 的
  ``tool_result_max_chars`` 截断是两道互补防线)。

用法示例::

    from mainspring_coding_tools.search import build_search_tools

    tools = build_search_tools(SafetyPolicy(Path.cwd()))
    # grep(pattern="class Runner", mode="content", file_glob="*.py")
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from mainspring.tool import Tool, tool

from .payload import base_payload, truncated_slice
from .safety import SKIP_DIRS, SafetyPolicy, UnsafePath

__all__ = ["GrepMode", "build_search_tools", "glob_payload", "grep_payload"]

GrepMode = Literal["files_with_matches", "content", "count"]
_DEFAULT_LIMIT = 200
_MODES: tuple[str, ...] = ("files_with_matches", "content", "count")


def glob_payload(
    policy: SafetyPolicy, *, pattern: str, limit: int = _DEFAULT_LIMIT
) -> dict[str, Any]:
    """glob 纯逻辑:相对根的模式匹配,按修改时间倒序,跳过构建产物与根外符号链接。"""
    if limit < 1:
        raise ValueError(f"limit 必须为正,收到 {limit}")
    raw = Path(pattern)
    if raw.is_absolute() or ".." in raw.parts:
        raise UnsafePath(f"拒绝越界的 glob 模式:{pattern}")
    matches: list[Path] = []
    for candidate in policy.root.glob(pattern):
        if not candidate.is_file() or not policy.contains(candidate):
            continue
        parts = candidate.resolve().relative_to(policy.root).parts
        if any(part in SKIP_DIRS for part in parts[:-1]):
            continue
        matches.append(candidate)
    # 二级键用相对路径:mtime 相同的文件(同一批写入)也要有确定顺序,快照才稳
    matches.sort(key=lambda item: (-item.stat().st_mtime, policy.relative(item)))
    limited, truncated = truncated_slice(matches, limit)
    entries: list[dict[str, Any]] = [
        {"path": policy.relative(item), "size": item.stat().st_size} for item in limited
    ]
    return base_payload(
        "glob",
        pattern=pattern,
        count=len(matches),
        truncated=truncated,
        matches=entries,
        text="\n".join(entry["path"] for entry in entries),
    )


def grep_payload(
    policy: SafetyPolicy,
    *,
    pattern: str,
    path: str = ".",
    file_glob: str = "*",
    mode: GrepMode = "content",
    max_matches: int = _DEFAULT_LIMIT,
) -> dict[str, Any]:
    """grep 纯逻辑:正则 + 文件类型过滤,三模式共用一次扫描,结果结构不同但同协议。"""
    if mode not in _MODES:
        raise ValueError(f"未知 grep 模式 {mode};可用:{', '.join(_MODES)}")
    if max_matches < 1:
        raise ValueError(f"max_matches 必须为正,收到 {max_matches}")
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"非法正则 {pattern!r}:{exc};请修正后重试") from exc
    base = policy.resolve(path)
    if not base.exists():
        raise ValueError(f"检索路径不存在:{path}")

    hits: list[tuple[str, int, str]] = []
    for candidate in policy.iter_files(path, file_glob):
        relative = policy.relative(candidate)
        for number, line in enumerate(
            candidate.read_text(encoding="utf-8", errors="replace").splitlines(), 1
        ):
            if "\x00" in line:  # 二进制文件被 file_glob 兜进来时跳过,不污染命中列表
                continue
            if compiled.search(line):
                hits.append((relative, number, line))

    common: dict[str, Any] = {
        "pattern": pattern,
        "path": path,
        "file_glob": file_glob,
        "mode": mode,
    }
    if mode == "content":
        limited, truncated = truncated_slice(hits, max_matches)
        entries: list[dict[str, Any]] = [
            {"path": item[0], "line": item[1], "text": item[2]} for item in limited
        ]
        return base_payload(
            "grep",
            **common,
            count=len(hits),
            truncated=truncated,
            matches=entries,
            text="\n".join(f"{e['path']}:{e['line']}→{e['text']}" for e in entries),
        )

    counts: dict[str, int] = {}
    for relative, _number, _text in hits:
        counts[relative] = counts.get(relative, 0) + 1
    files: list[dict[str, Any]] = [
        {"path": key, "count": value} for key, value in sorted(counts.items())
    ]
    limited_files, truncated_files = truncated_slice(files, max_matches)
    return base_payload(
        "grep",
        **common,
        count=len(hits),
        truncated=truncated_files,
        files=limited_files,
        text="\n".join(f"{e['path']}:{e['count']}" for e in limited_files),
    )


def build_search_tools(policy: SafetyPolicy) -> list[Tool]:
    """产出 glob / grep 两个只读工具;策略由工厂闭包定死,不进模型可见参数。"""

    def glob(pattern: str, limit: int = _DEFAULT_LIMIT) -> dict[str, Any]:
        """按 glob 模式列出项目内文件路径,按修改时间倒序;结果超限时标记 truncated。"""
        return glob_payload(policy, pattern=pattern, limit=limit)

    def grep(
        pattern: str,
        path: str = ".",
        file_glob: str = "*",
        mode: GrepMode = "content",
        max_matches: int = _DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """用正则检索项目内文本;mode 可选 content(命中行)/ files_with_matches / count。"""
        return grep_payload(
            policy,
            pattern=pattern,
            path=path,
            file_glob=file_glob,
            mode=mode,
            max_matches=max_matches,
        )

    # 闭包 + PEP 563 的字符串注解无法被 @tool 的 get_type_hints 稳定解析,
    # 显式还原成真实类型对象(同 files.py,与 M7 @sandboxed 同款防御)。
    glob.__annotations__ = {"pattern": str, "limit": int, "return": dict[str, Any]}
    grep.__annotations__ = {
        "pattern": str,
        "path": str,
        "file_glob": str,
        "mode": GrepMode,
        "max_matches": int,
        "return": dict[str, Any],
    }
    return [
        tool(
            glob,
            name="glob",
            description=(
                "按 glob 模式列出项目内文件路径(如 core/*.py、**/*.md),按修改时间倒序;"
                "返回结构化路径列表与截断标志。路径必须相对项目根。"
            ),
            strict=True,
            timeout=15.0,
        ),
        tool(
            grep,
            name="grep",
            description=(
                "用正则表达式检索项目内文本文件;path 为相对根目录,file_glob 过滤文件类型,"
                "mode 取 content(命中行)/ files_with_matches(命中文件)/ count(每文件命中数)。"
                "返回结构化命中列表与截断标志。"
            ),
            strict=True,
            timeout=30.0,
        ),
    ]
