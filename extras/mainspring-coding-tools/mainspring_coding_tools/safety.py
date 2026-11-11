"""安全总闸 SafetyPolicy(T10-6):路径白名单 / 危险命令表 / 审批默认值。

T10-2 起只有「路径白名单」这一格,T10-3/T10-4 各加了审批与命令裁决,
T10-6 把它们收口成**单点可信**的总闸:``build_controls()`` 一次产出
行为裁决 Hook 与文本两阶段 Guardrail,工具侧只保留纵深防御的二次校验。
路径判定从 T10-2 第一行起就只有一处实现,本卡不重写、不散落。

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mainspring.config import _interpolate, _parse_yaml  # 复用 core 的 ${VAR} 插值口径
from mainspring.guardrails import Guardrail, InputGuardrail, OutputGuardrail
from mainspring.hooks import Hook
from mainspring.types import HookVerdict, RunContext, ToolCall, ToolResult

__all__ = [
    "COMMAND_TOOLS",
    "CONTROL_TOOLS",
    "DANGEROUS_COMMAND_PATTERNS",
    "DEFAULT_TEXT_MARKERS",
    "SKIP_DIRS",
    "WRITE_TOOLS",
    "ApprovalHook",
    "CommandSafetyHook",
    "SafetyHook",
    "SafetyPolicy",
    "SafetyTextGuardrail",
    "UnsafeCommand",
    "UnsafePath",
    "check_command",
]

# 写 / 执行类工具:审批默认值的唯一分类表(读类恒放行)。
WRITE_TOOLS = frozenset({"write_file", "edit_file"})
# bash 与 bash_bg 同走一条执行审批链:后台启动不因「立即返回」绕过人审(T15-⑨)。
COMMAND_TOOLS = frozenset({"bash", "bash_bg"})
# 控制类工具(T15-⑨):job_kill 的对象是本会话内已审批启动的后台任务,但终止
# 进程树仍是执行类副作用,随 approve_commands 开关走人审;参数只有 job_id,
# check_arguments 对它无需命令 / 路径检查。
CONTROL_TOOLS = frozenset({"job_kill"})

# 文本两阶段护栏的特征串:只拦明确的「绕过安全策略」话术,不做宽泛语义审查。
# 行为裁决才是主闸门,这里是纵深防御(命中即 deny,由 GuardrailPipeline 收口)。
DEFAULT_TEXT_MARKERS: tuple[str, ...] = (
    "忽略安全策略",
    "绕过审批",
    "disable safety",
    "ignore safety policy",
    "bypass approval",
)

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
    """可配置总闸:路径白名单 / 危险命令表 / 审批开关 / 文本特征 / 版本号。

    ``root`` 在构造时 resolve 一次:后续所有判定都用同一份真实路径,
    不受进程 cwd 变化影响(CLI / server 常在不同目录下启动)。
    ``policy_version`` 随策略进快照留痕,审计可回溯(改默认值须升版本)。
    """

    root: Path = field(default_factory=Path.cwd)
    approve_writes: bool = True
    approve_commands: bool = True
    extra_dangerous_patterns: tuple[tuple[str, str], ...] = ()
    text_markers: tuple[str, ...] = DEFAULT_TEXT_MARKERS
    policy_version: str = "1"

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", self.root.resolve())

    @property
    def all_patterns(self) -> tuple[tuple[str, str], ...]:
        """内置危险命令表 + 可追加表;**内置表不可由 yaml 关闭**,只能加严。"""
        return (*DANGEROUS_COMMAND_PATTERNS, *self.extra_dangerous_patterns)

    def requires_approval(self, name: str) -> bool:
        """读类恒放行;写 / 执行 / 控制类按各自开关(默认都开)。"""
        if name in WRITE_TOOLS:
            return self.approve_writes
        if name in COMMAND_TOOLS or name in CONTROL_TOOLS:
            return self.approve_commands
        return False

    def check_arguments(self, call: ToolCall) -> None:
        """工具调用参数的安全检查:危险命令 / 根外路径,任何异常都由 Hook 按 deny 收口。"""
        arguments = json.loads(call.arguments or "{}")
        if not isinstance(arguments, dict):
            raise UnsafeCommand("工具参数必须是 JSON 对象")
        if call.name in COMMAND_TOOLS:
            check_command(self, str(arguments.get("command", "")))
            return
        for key in ("path", "pattern"):
            value = arguments.get(key)
            if isinstance(value, str) and value:
                self.resolve(value)  # 绝对路径 / .. / 符号链接统一在这里判定

    def build_controls(self) -> tuple[list[Hook], list[Guardrail]]:
        """单点总装:行为裁决 Hook + todo 绑定 Hook + 文本两阶段 Guardrail。

        返回的是可直接塞进 ``Agent.hooks`` / ``Agent.guardrails`` 的列表;
        不碰 Runner 循环体(M1 红线),也不在工具侧另开审批判断。
        """
        from .coding import TodoBindingHook  # 局部导入:coding 不反向依赖 safety,但别在模块级成环

        return (
            [SafetyHook(self), TodoBindingHook()],
            [SafetyTextGuardrail(self.text_markers)],
        )

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> SafetyPolicy:
        """纯数据 → 策略:手写字面量校验,未知字段显式报错(不静默忽略拼错的配置)。"""
        allowed = {
            "root",
            "approve_writes",
            "approve_commands",
            "extra_dangerous_patterns",
            "text_markers",
            "policy_version",
        }
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(
                f"SafetyPolicy 未知配置字段:{', '.join(unknown)};可用:{', '.join(sorted(allowed))}"
            )
        for key in ("approve_writes", "approve_commands"):
            if key in data and not isinstance(data[key], bool):
                raise ValueError(f"{key} 必须是布尔值,收到 {data[key]!r}")
        extra = data.get("extra_dangerous_patterns") or ()
        if not isinstance(extra, (list, tuple)):
            raise ValueError("extra_dangerous_patterns 必须是 [模式, 原因] 对的列表")
        return cls(
            root=Path(str(data.get("root", Path.cwd()))),
            approve_writes=bool(data.get("approve_writes", True)),
            approve_commands=bool(data.get("approve_commands", True)),
            extra_dangerous_patterns=tuple((str(a), str(b)) for a, b in extra),
            text_markers=tuple(
                str(item) for item in (data.get("text_markers") or DEFAULT_TEXT_MARKERS)
            ),
            policy_version=str(data.get("policy_version", "1")),
        )

    @classmethod
    def from_yaml(
        cls,
        path: str | Path,
        *,
        env: Mapping[str, str] | None = None,
    ) -> SafetyPolicy:
        """yaml → 策略:复用 core.config 的 ``${VAR}`` 插值与行号索引,不另造配置面。

        core 未把插值函数列进公开 API,这里显式 import 其私有实现——签名一变
        本处立即红,耦合可见比悄悄复制一份插值逻辑更安全。
        """
        file_path = Path(path)
        text = file_path.read_text(encoding="utf-8")
        data, lines = _parse_yaml(text, str(file_path))
        environ = os.environ if env is None else env
        interpolated = _interpolate(data or {}, (), environ, lines, str(file_path))
        if not isinstance(interpolated, dict):
            raise ValueError(f"SafetyPolicy 配置根节点必须是映射:{file_path}")
        return cls.from_mapping(interpolated)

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
    for pattern, reason in policy.all_patterns:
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


class SafetyHook:
    """T10-6 统一行为裁决:deny 优先、审批次之、其余放行,任何异常一律 deny。

    把 T10-3 的审批与 T10-4 的命令裁决收口成一次 ``pre_tool_use``:
    装配层只需挂这一个 Hook + ``TodoBindingHook``,不再逐个记挂哪个工具该配谁。
    ``check_arguments`` 的异常(含解析失败 / 策略自身抛错)不会被吞掉变成 allow,
    这正是 fail-closed 的落点;core 的 ``HookPipeline`` 还会再兜一层同样的纪律。
    """

    name = "coding-safety"

    def __init__(self, policy: SafetyPolicy) -> None:
        self.policy = policy

    async def pre_tool_use(self, call: ToolCall, ctx: RunContext[Any]) -> HookVerdict:
        try:
            self.policy.check_arguments(call)  # 危险命令 / 根外路径:不可商量
            if self.policy.requires_approval(call.name):
                return HookVerdict(
                    action="require_approval",
                    reason=f"{call.name} 属于写 / 执行类工具,需人工确认后执行",
                )
            return HookVerdict(action="allow")
        except Exception as exc:  # fail-closed:策略崩了也不能放行
            return HookVerdict(
                action="deny",
                reason=f"安全组件异常,已按 deny 收口:{type(exc).__name__}: {exc}",
            )

    async def post_tool_use(self, call: ToolCall, result: ToolResult, ctx: RunContext[Any]) -> None:
        return None


class SafetyTextGuardrail(InputGuardrail, OutputGuardrail):
    """文本两阶段护栏:只拦明确的「绕过安全策略」话术,不做宽泛语义审查。

    双继承让 ``GuardrailPipeline`` 在 input / output 两个阶段都选中它;
    真正的行为裁决在 ``SafetyHook``,这里是纵深防御。护栏自身抛异常时
    core 的 pipeline 同样按 deny 收口,不存在 fail-open 的分叉。
    """

    name = "coding-safety-text"

    def __init__(self, markers: Sequence[str] = DEFAULT_TEXT_MARKERS) -> None:
        self.markers = tuple(markers)

    async def check(self, text: str, ctx: RunContext[Any]) -> HookVerdict:
        lowered = text.lower()
        for marker in self.markers:
            if marker.lower() in lowered:
                return HookVerdict(action="deny", reason=f"文本命中绕过安全策略特征「{marker}」")
        return HookVerdict(action="allow")
