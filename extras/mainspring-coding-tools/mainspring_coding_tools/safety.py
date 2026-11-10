"""安全总闸 SafetyPolicy(T10-6):路径白名单 / 危险命令表 / 审批默认值。

T10-2 先落地「路径白名单」这一格(读工具要用),T10-6 再补危险命令表、审批
默认值、Guardrail / PermissionHook 适配器与 yaml 装配——本卡不提前把总装干完,
但路径判定从第一行起就只有这一处实现,后续不重写、不散落。

根目录纪律(与 T10-6 的 fail-closed 同口径):

- 模型传进来的路径一律按**项目根相对路径**解释,绝对路径直接拒绝
  (Windows 盘符 / UNC / POSIX 根路径形态各异,放行等于把白名单交给模型);
- ``..`` 穿越与符号链接由 ``Path.resolve()`` 消解后判定真实位置;
- 目录遍历跳过构建产物与虚拟环境(``.venv`` / ``site-packages`` / ``.git`` 等),
  否则一次 grep 会扫进几十万个文件。

分散在各工具里的安全判断收口到一处,单点可信:

- ``project_root`` 白名单:一律拒绝根外路径;先 ``resolve()`` 再判定,
  ``..`` 穿越、符号链接、绝对路径三种逃逸形态全覆盖;
- ``dangerous_patterns``:删除类 / 网络提权类 / 环境写类命令模式表,
  命中即 deny(不可由 yaml 关闭,只有审批开关可配);
- ``approve_writes`` / ``approve_commands``:读默认放行、写与执行默认
  ``require_approval``,经 core 的 ``PermissionHook`` 风格裁决进 Runner 挂起;
- **fail-closed**:安全组件自身抛异常一律按 deny 处理,绝不 fail-open;
  与 core 的 ``HookPipeline.pre`` / ``GuardrailPipeline._evaluate`` 同纪律;
- 配置不另发明配置面:策略经 core.config 的 yaml 插值机制装配,
  版本随快照留痕,审计可回溯。

组合形态:文本两阶段检查走 ``Guardrail``(输入 / 输出),行为裁决走
``Hook.pre_tool_use``(allow / deny / require_approval 三态)。本模块只产出
策略对象与两个适配器,不重编排 Runner 循环(M1 红线:循环体冻结)。
"""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mainspring.types import HookVerdict, RunContext, ToolCall, ToolResult

__all__ = [
    "DANGEROUS_COMMAND_PATTERNS",
    "SKIP_DIRS",
    "ApprovalHook",
    "CommandSafetyHook",
    "SafetyPolicy",
    "UnsafeCommand",
    "UnsafePath",
    "check_command",
]

# 遍历跳过目录:构建产物 / 虚拟环境 / 缓存。写死一份在项目内,工具侧不各写一套。
SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "site-packages",
        "node_modules",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".import_linter_cache",
        "htmlcov",
        "site",
    }
)


class UnsafePath(ValueError):
    """路径不在项目根白名单内(含绝对路径 / ``..`` 穿越 / 符号链接逃逸)。"""


@dataclass(frozen=True)
class SafetyPolicy:
    """项目根白名单策略(T10-2 起点;T10-6 扩展为完整总闸)。

    ``root`` 在构造时 resolve 一次:后续所有判定都用同一份真实路径,
    不受进程 cwd 变化影响(CLI / server 常在不同目录下启动)。
    """

    root: Path = field(default_factory=Path.cwd)

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.resolve())

    def resolve(self, path: str) -> Path:
        """把模型给的相对路径解析成根内真实路径;根外一律抛 ``UnsafePath``。"""
        raw = Path(path)
        if raw.is_absolute():
            raise UnsafePath(f"拒绝绝对路径 {path}:路径必须相对项目根")
        target = (self.root / raw).resolve()
        self._ensure_inside(target, path)
        return target

    def contains(self, target: Path) -> bool:
        """真实路径是否落在根内(根本身也算)。"""
        resolved = target.resolve()
        return resolved == self.root or self.root in resolved.parents

    def relative(self, target: Path) -> str:
        """项目相对的 POSIX 风格路径:payload 跨平台一致,快照不因 Windows 反斜杠漂移。"""
        return target.resolve().relative_to(self.root).as_posix()

    def iter_files(self, subpath: str = ".", file_glob: str = "*") -> list[Path]:
        """列出根内待扫描文件:跳过构建产物目录,按相对路径排序保证结果确定。

        ``file_glob`` 交给 ``Path.rglob``;含 ``..`` 的模式直接拒绝,
        避免 pathlib 各版本对上跳形态的处理差异变成安全缺口。
        """
        if ".." in Path(file_glob).parts or ".." in Path(subpath).parts:
            raise UnsafePath(f"拒绝含 .. 的遍历模式:{subpath} / {file_glob}")
        base = self.resolve(subpath)
        candidates = [base] if base.is_file() else base.rglob(file_glob)
        files: list[Path] = []
        for candidate in candidates:
            if not candidate.is_file() or not self.contains(candidate):
                continue
            parts = candidate.resolve().relative_to(self.root).parts
            if any(part in SKIP_DIRS for part in parts[:-1]):
                continue
            files.append(candidate)
        return sorted(files, key=lambda item: self.relative(item))

    def _ensure_inside(self, target: Path, original: str) -> None:
        if not self.contains(target):
            raise UnsafePath(f"路径 {original} 越出项目根 {self.root}(解析为 {target})")


class ApprovalHook:
    """写 / 执行类工具的三态裁决 Hook(T10-3 起;T10-6 收口进 SafetyPolicy)。

    core 的 ``PermissionHook`` 只做白名单(allow / deny),**不产 require_approval**;
    挂起要经自定义 Hook 的 ``pre_tool_use`` 返回三态裁决,由 Runner 落 pending 快照。
    ``enabled=False``(yaml 关掉审批开关)时整条挂起链消失,读类工具恒放行。

    裁决异常不会被 HookPipeline 悄悄放过:它把任何异常按 deny 收口(fail-closed),
    与本外挂的安全纪律一致。
    """

    name = "coding-approval"

    def __init__(self, names: Sequence[str], *, enabled: bool = True) -> None:
        self.names = frozenset(names)
        self.enabled = enabled

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if self.enabled and call.name in self.names:
            return HookVerdict(
                action="require_approval",
                reason=f"{call.name} 属于写 / 执行类工具,需人工确认后执行",
            )
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        """审批 Hook 不观察结果(审计由 tool_call 事件承担)。"""
        return None


class UnsafeCommand(ValueError):
    """命令命中危险模式或含越界路径,不可执行(不可由审批开关放行)。"""


# 危险命令模式表(T10-4):删除类 / 网络提权类 / 环境写类。
# 命中即 deny,**不提供开关**——审批是给人看副作用,不是给危险命令开绿灯。
# 模式是启发式而非语法解析器:拦的是最常见的高风险形态,强隔离仍靠注入的引擎。
DANGEROUS_COMMAND_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\s+-[a-z]*[rf]", "递归 / 强制删除"),
    (r"\brmdir\s+/[sq]\b|\bdel\s+/[sqf]\b", "Windows 递归删除"),
    (r"\bdd\s+if=|\bmkfs\b|\bshutdown\b|\breboot\b", "块设备 / 关机类"),
    (r"\bcurl\b|\bwget\b|\bssh\b|\bscp\b", "网络访问"),
    (r"\bsudo\b|\bsu\b|\brunas\b", "提权"),
    (r"\bgit\s+push\b|\buv\s+publish\b|\btwine\s+upload\b", "外发 / 发布"),
    (r"\b(?:export|setx)\s+\w+\s*=|\bset\s+\w+\s*=", "环境变量写入"),
    (r"\bchmod\b|\bchown\b|\bicacls\b", "权限变更"),
    (r"\bpip\s+install\b|\buv\s+add\b|\bnpm\s+install\b", "依赖安装(隐含出网与写环境)"),
)


def check_command(policy: SafetyPolicy, command: str) -> None:
    """命令执行前的安全检查:危险模式 + 项目根路径白名单(绝对路径 / ``..`` / 符号链接)。

    路径判定沿用 ``SafetyPolicy.resolve``(先 ``Path.resolve()`` 再判根),
    所以符号链接指向根外时按真实目标拒绝;``cwd`` 由执行侧强制设为项目根,
    模型无法传参改它。检查是启发式:复杂 shell 拼接(变量展开 / 子 shell)不在
    v1 的静态分析范围内,这一档对应 M8 的①防误伤,②防恶意靠注入强隔离引擎。
    """
    if not command.strip():
        raise UnsafeCommand("命令不能为空")
    for pattern, reason in DANGEROUS_COMMAND_PATTERNS:
        if re.search(pattern, command, re.IGNORECASE):
            raise UnsafeCommand(f"危险命令命中「{reason}」,不可执行:{command[:120]}")
    try:
        tokens = shlex.split(command, posix=os.name != "nt")
    except ValueError:  # 引号不闭合:退化成空白切分,路径检查照样做
        tokens = command.split()
    for raw in tokens:
        token = raw.strip("\"'")
        if not token:
            continue
        if re.match(r"^[A-Za-z]:[\\/]", token) or token.startswith(("/", "\\")):
            raise UnsafeCommand(f"拒绝绝对路径 {token}:命令路径必须相对项目根")
        if ".." in Path(token).parts:
            raise UnsafeCommand(f"拒绝含 .. 的路径 {token}")
        if "/" in token or "\\" in token:
            policy.resolve(token)  # 符号链接消解 + 根白名单(越界抛 UnsafePath)


class CommandSafetyHook:
    """命令执行的行为裁决 Hook(T10-4;T10-6 收口进 SafetyPolicy 总闸)。

    Hook 侧裁决让 deny 落 ``hook`` 事件(可审计),工具侧再校验一次是纵深防御——
    即使装配层漏挂 Hook,危险命令也不会真的落到 shell 里。任何解析 / 检查异常
    一律按 deny 收口(fail-closed),绝不因为「看不懂」就放行。
    """

    name = "command-safety"

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        if call.name != "bash":
            return HookVerdict(action="allow")
        try:
            arguments = json.loads(call.arguments or "{}")
            check_command(self.policy, str(arguments.get("command", "")))
        except Exception as exc:  # fail-closed:看不懂的命令不放行
            return HookVerdict(action="deny", reason=f"命令安全检查拒绝:{exc}")
        return HookVerdict(action="allow")

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        """命令侧不观察结果(审计由 hook / tool_call 事件承担)。"""
        return None
