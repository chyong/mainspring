"""命令执行工具 bash(T10-4)与沙箱引擎注入边界。

**为什么不能直接用 ``@sandboxed`` 包整个工具**:M7 worker 的 audit hook 明确拒绝
``subprocess.Popen``(「沙箱里再起进程 = 隔离承诺作废」),而命令执行工具的本体就是
启动一个进程。二者不可能共用同一条 worker 帧协议,硬套只会得到一个运行时必红的
工具。M8 引擎抽象里可复用的部分是引擎层 ``check_available()``(注册期能力探测)、
``env(policy)``(环境收敛)与强隔离启动前缀,不是 Python worker 本身。

因此本模块定死一条装配口径:

- 外挂**不 import** ``mainspring_sandbox``(import-linter 的 extras independence
  契约是硬红线),引擎实例由 CLI / server 装配层注入,形状用本模块的 Protocol
  描述(鸭子类型,实现方是 M8 的 ``SubprocessEngine`` / ``BwrapEngine``);
- 宿主侧用 stdlib ``subprocess`` 启动 shell,工作目录 = 项目根,墙钟超时
  terminate → 宽限 → kill(沿用 sandbox 的 ``_terminate`` 语义),stdout/stderr
  合并捕获并截断;
- 危险命令模式表(删除类 / 网络提权类 / 环境写类)命中即 deny,不可商量;
  写类与执行类默认 ``require_approval``,与 T10-3 共用同一条 HITL 链;
- exit code 非零是**正常结果**(附 stderr),不是框架错误;
- 结构化 payload 固定为命令 / cwd / exit_code / stdout / stderr / duration_ms /
  truncated / timed_out,前端 bash 卡片直接消费。

跨进程序列化仍遵守 M7 的 JSON 帧纪律:参数和返回值必须可 JSON 序列化,
不传文件句柄 / 连接对象。

**引擎注入协议(鸭子类型,零 import)**:``CommandEngine`` 只要有
``check_available()`` / ``env(policy)`` 与「启动前缀」即可。M8 的
``SubprocessEngine`` / ``BwrapEngine`` / ``SeatbeltEngine`` 通过公开的
``command(request, policy)`` 提供前缀(剥掉末尾固定 worker argv),默认内置
``LocalEngine`` 通过 ``shell_prefix(policy)`` 返回空前缀。装配层把引擎实例送进来,
外挂侧不出现任何 ``mainspring_sandbox`` 字样——import-linter 的 extras
independence 契约因此仍是 KEPT。

**attach/release 可选钩子**:Windows 的 Job Object 约束(②档的 Windows 兑现)
不是前缀形态——``cmd /c`` 只能整串执行,无前缀可加。带句柄生命周期约束的引擎
可另选提供 ``attach(proc) -> handle``(Popen 后挂约束)与 ``release(handle)``
(命令生命周期结束时收约束)。本模块对二者只做鸭子类型探测:有 ``attach``
就在 Popen 后调用(失败即杀掉刚起的进程并原样上抛,不留孤儿),收尾时统一
``release``。``WindowsJobEngine`` 的 KILL_ON_JOB_CLOSE 在 release 时内核级
杀整棵树,散兵孙进程被内核兜底。
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from mainspring.tool import Tool, tool

from .payload import base_payload
from .safety import SafetyPolicy, check_command

__all__ = [
    "CommandEngine",
    "CommandPolicy",
    "LocalEngine",
    "build_shell_tools",
    "run_command",
]

_WORKER_ARGV = (sys.executable, "-m", "mainspring_sandbox.worker")
_MAX_TIMEOUT_S = 300.0
_MAX_OUTPUT_CHARS = 50_000


@dataclass(frozen=True)
class CommandPolicy:
    """命令执行策略:形状与 M8 ``SandboxPolicy`` 的公共字段对齐(鸭子类型可互喂)。

    ``paths`` / ``allow_network`` / ``env_allowlist`` 供强隔离引擎的
    ``command(request, policy)`` 翻译策略;``timeout_s`` / ``max_output_chars``
    由宿主侧共享管道消费。不 import SandboxPolicy,避免外挂间依赖箭头。
    """

    timeout_s: float = 30.0
    max_output_chars: int = 20_000
    paths: tuple[str, ...] = ()
    allow_network: bool = False
    env_allowlist: tuple[str, ...] = ()


@runtime_checkable
class CommandEngine(Protocol):
    """注入引擎的最小契约(M8 引擎天然满足,见模块 docstring)。

    ``attach`` / ``release`` 是可选句柄生命周期钩子,不在 Protocol 形状内:
    前缀型引擎(M8 全家)不需要,句柄型引擎(WindowsJobEngine)自带,本模块
    用 ``getattr`` 探测——鸭子类型保持零 import 红线。
    """

    def check_available(self) -> None:
        """注册期能力探测;缺引擎必须显式报错,不静默降级。"""
        ...

    def env(self, policy: CommandPolicy) -> dict[str, str]:
        """收敛后的子进程环境变量。"""
        ...


class LocalEngine:
    """默认引擎(①防误伤档):本机 shell 直跑,零前缀、零第三方依赖。

    环境变量沿用 ``M8 SubprocessEngine.env`` 的最小维持口径,但保留 PATH——
    命令执行工具要能找到 python / pytest;这一档不承诺隔离,防恶意靠注入
    ``BwrapEngine`` / ``SeatbeltEngine``(②档,真机拦截待补)。
    """

    name = "local"

    def check_available(self) -> None:
        return None

    def shell_prefix(self, policy: CommandPolicy) -> list[str]:
        return []

    def env(self, policy: CommandPolicy) -> dict[str, str]:
        keys = ("PATH", "SystemRoot", "COMSPEC", "PATHEXT", "TEMP", "TMP")
        env = {key: value for key in keys if (value := os.environ.get(key)) is not None}
        env["PYTHONIOENCODING"] = "utf-8"  # Windows 控制台中文输出按 UTF-8 解码
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        for key in policy.env_allowlist:
            if (value := os.environ.get(key)) is not None:
                env[key] = value
        return env


def _engine_prefix(engine: CommandEngine, policy: CommandPolicy) -> list[str]:
    """取引擎启动前缀:M8 引擎走 ``command()``,自定义引擎走 ``shell_prefix()``。

    M8 的 ``command()`` 末尾恒定是 worker argv,剥掉它剩下的就是 bwrap /
    sandbox-exec 前缀。末尾不匹配时显式报错——引擎升级改了 worker 启动形态,
    宁可装配即红,也不静默丢掉隔离前缀(这正是 M8 能力标志纪律的延伸)。
    """
    custom = getattr(engine, "shell_prefix", None)
    if callable(custom):
        return list(custom(policy))
    command_fn = getattr(engine, "command", None)
    if not callable(command_fn):
        raise TypeError(f"引擎 {type(engine).__name__} 既不提供 shell_prefix 也不提供 command")
    argv = list(command_fn({"v": 1}, policy))
    if tuple(argv[-3:]) != _WORKER_ARGV:
        raise ValueError(
            f"引擎 {type(engine).__name__} 的 command() 末尾不是已知 worker argv,"
            "拒绝在未知形态下丢弃隔离前缀"
        )
    return argv[:-3]


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return f"{text[:limit]}\n...[输出已截断,共 {len(text)} 字符]", True


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    """terminate → 宽限 2s → kill,沿用 M8 共享管道的真取消语义(不 import 它)。

    Windows 额外先 ``taskkill /T``:``cmd.exe /c`` 会派生孙进程,只 terminate
    外壳的话 stdout 句柄仍被孙进程持有,``communicate()`` 会一直等到它自己退出,
    「超时」就只剩个标志、没有真取消。taskkill 不可用时退回原路径(best effort),
    并把这条限制写进指南,不假装跨进程树强杀是承诺面。
    """
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
    try:
        proc.terminate()  # 进程可能已被 taskkill 收掉,terminate 对已退出进程是 no-op
        proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=2.0)


def _spawn(
    policy: SafetyPolicy,
    command: str,
    engine: CommandEngine,
    config: CommandPolicy,
) -> tuple[subprocess.Popen[bytes], Any]:
    """安全检查之后的公共启动路径(前台 ``run_command`` 与后台任务共用)。

    引擎启动前缀(可选强隔离)→ cmd /c 整串(Windows)或 argv 列表(POSIX)→
    Popen → ``attach`` 句柄钩子(可选)。返回 ``(proc, handle)``,句柄由调用方在
    生命周期结束时 ``release``;前台命令随 communicate 收尾,后台任务随收割终止。
    """
    check_command(policy, command)  # 纵深防御:Hook 漏挂时这里仍然拒绝
    prefix = _engine_prefix(engine, config)
    shell = os.environ.get("COMSPEC", "cmd.exe") if os.name == "nt" else "/bin/sh"
    flag = "/c" if os.name == "nt" else "-c"
    # Windows 的 cmd.exe /c 对 argv 列表里的嵌套双引号会拆碎(实测
    # `python -c "print(1)"` 会变成 `-c "import` + 语法错误),必须传整条命令
    # 字符串让 cmd 自己按命令行解析;POSIX 侧保持 argv 列表,强隔离前缀才拼得上。
    if os.name == "nt":
        if prefix:
            raise ValueError(
                "Windows 走 cmd /c 整串形态,不支持前缀型强隔离引擎;"
                "Windows 侧约束请注入 WindowsJobEngine(attach/release 钩子)"
            )
        launch: str | list[str] = f'"{shell}" {flag} {command}'
    else:
        launch = [*prefix, shell, flag, command]
    proc = subprocess.Popen(
        launch,
        cwd=policy.root,  # 工作目录由宿主定死,模型无法传参改它
        stdin=subprocess.DEVNULL,  # 不许等输入(MCP/单通道协议的死等教训)
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=engine.env(config),
    )
    handle: Any = None
    attach = getattr(engine, "attach", None)
    if callable(attach):
        try:
            handle = attach(proc)  # 句柄型引擎在 Popen 后挂约束(Job Object)
        except BaseException:
            proc.kill()  # 挂约束失败不留孤儿,再原样上抛
            raise
    return proc, handle


def run_command(
    policy: SafetyPolicy,
    command: str,
    *,
    engine: CommandEngine | None = None,
    command_policy: CommandPolicy | None = None,
    timeout_s: float = 0.0,
    max_output_chars: int = 0,
) -> dict[str, Any]:
    """执行一条 shell 命令并返回结构化 payload(纯逻辑入口,便于直接做用例)。

    三层防护:``check_command``(危险模式 + 路径白名单)→ 引擎启动前缀(可选强隔离)
    → 墙钟真取消。exit code 非零是正常结果,不会变成 ``is_error`` 的 ToolResult。
    """
    chosen: CommandEngine = engine if engine is not None else LocalEngine()
    chosen.check_available()  # 注册期已验,执行期再验一次不贵
    config = command_policy or CommandPolicy()
    timeout = min(_MAX_TIMEOUT_S, timeout_s if timeout_s > 0 else config.timeout_s)
    limit = min(
        _MAX_OUTPUT_CHARS, max_output_chars if max_output_chars > 0 else config.max_output_chars
    )
    started = time.monotonic()
    proc, handle = _spawn(policy, command, chosen, config)
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate(proc)
        out, err = proc.communicate()
        timed_out = True
    finally:
        # 收约束:KILL_ON_JOB_CLOSE 让内核杀掉树内残留(含持有 stdout 的孙进程)。
        # 前缀型引擎没有 release,此处为 no-op。
        release = getattr(chosen, "release", None)
        if handle is not None and callable(release):
            release(handle)
    duration_ms = int((time.monotonic() - started) * 1000)
    stdout, stdout_clipped = _clip(out.decode("utf-8", errors="replace"), limit)
    stderr, stderr_clipped = _clip(err.decode("utf-8", errors="replace"), limit)
    projection = f"$ {command}\nexit_code={proc.returncode}"
    if stdout:
        projection += f"\n{stdout}"
    if stderr:
        projection += f"\n[stderr]\n{stderr}"
    if timed_out:
        projection += f"\n[超时 {timeout}s,进程已终止]"
    return base_payload(
        "bash",
        command=command,
        cwd=".",
        exit_code=proc.returncode,
        stdout=stdout,
        stderr=stderr,
        duration_ms=duration_ms,
        truncated=stdout_clipped or stderr_clipped,
        timed_out=timed_out,
        text=projection,
    )


def build_shell_tools(
    policy: SafetyPolicy,
    *,
    engine: CommandEngine | None = None,
    command_policy: CommandPolicy | None = None,
) -> list[Tool]:
    """产出 bash 工具;引擎由装配层注入,注册期做能力探测(缺引擎即报错)。"""
    chosen: CommandEngine = engine if engine is not None else LocalEngine()
    chosen.check_available()
    config = command_policy or CommandPolicy()
    # 装配期形状校验:引擎升级改了启动形态立即红,不把「前缀丢了」拖到执行时才发现
    _engine_prefix(chosen, config)

    def bash(command: str, timeout_s: float = 0.0, max_output_chars: int = 0) -> dict[str, Any]:
        """在项目根执行一条 shell 命令,返回退出码 / stdout / stderr / 超时与截断标志。"""
        return run_command(
            policy,
            command,
            engine=chosen,
            command_policy=config,
            timeout_s=timeout_s,
            max_output_chars=max_output_chars,
        )

    bash.__annotations__ = {
        "command": str,
        "timeout_s": float,
        "max_output_chars": int,
        "return": dict[str, Any],
    }
    return [
        tool(
            bash,
            name="bash",
            description=(
                "在项目根执行 shell 命令(构建 / 测试 / 搜索),返回退出码、stdout/stderr、"
                "耗时、超时与截断标志;timeout_s=0 用默认超时,max_output_chars=0 用默认上限。"
                "危险命令与项目根外路径一律拒绝。"
            ),
            strict=True,
            timeout=max(_MAX_TIMEOUT_S, config.timeout_s) + 10.0,
        )
    ]
