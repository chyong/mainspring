"""沙箱引擎扩展位(ADR-014,M8/T9-1)。

分层口径:**宿主侧帧管道与引擎实现分离**。

- 共享管道(本模块的 `_exchange`):写一行请求帧 → 等一行应答帧 → 墙钟超时即
  terminate→kill 真取消 → returncode / 错误帧兜底。任何引擎都得走这条管道,
  「必须应答」纪律(F1 教训)与「无残留进程」观测面因此只有一份实现;
- 引擎差异(可覆写钩子):`command(request, policy)` 决定 worker 怎么被启动、
  `env(policy)` 决定环境变量、`check_available()` 在**注册期**做能力探测。
  默认引擎直接 `[python, -m mainspring_sandbox.worker]`;强隔离引擎(T9-2)只需在
  命令前加 bwrap / sandbox-exec 前缀并翻译策略,worker 帧协议一字不改。

契约三条(所有引擎同等成立):
1. 超时 terminate 真取消,不留残留进程;
2. 任何失败路径都以错误帧回传,沉默 = 双向死等;
3. 工具参数与返回值必须可 JSON 序列化(跨进程边界)。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from .errors import SandboxError
from .policy import SandboxPolicy

__all__ = ["SandboxEngine", "SubprocessEngine", "_live_workers"]

# 测试观测面:当前存活的 worker 进程。spawn 即加入,退出(含超时 terminate)即移除;
# 正常返回 / 出错 / 超时三条路径最终都应清空——「无残留进程」契约用例盯这里。
_live_workers: set[subprocess.Popen[bytes]] = set()

# worker 的最小维持环境:python 解释器自身启动所需(Windows 缺 SystemRoot 会让
# 初始化 socket 层失败);用户环境变量一律不继承,只透传 env_allowlist 名单。
_BASE_ENV_KEYS_WIN = (
    "SystemRoot",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "LOCALAPPDATA",
    "PROGRAMFILES",
    "PROGRAMW6432",
)


@runtime_checkable
class SandboxEngine(Protocol):
    """沙箱引擎契约:`@sandboxed` 只认这三个方法,不认具体实现。

    `check_available()` 在装饰工厂调用时执行(注册期):平台缺引擎必须在这里显式
    抛 `UnsupportedEngine`,不静默降级到更弱的引擎(M2 能力标志纪律)。
    `execute()` 的 `main_path` 由实现自行从 func 推导,不进 Protocol 签名——
    它是 `__main__` 脚本重放的装配细节,不是引擎契约。
    """

    def check_available(self) -> None:
        """注册期能力探测;不可用则抛 UnsupportedEngine。"""
        ...

    def execute(
        self,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        policy: SandboxPolicy,
    ) -> Any:
        """执行一次工具调用并返回结果;失败抛 SandboxError / TimeoutError。"""
        ...


class SubprocessEngine:
    """默认引擎:通用 worker 子进程 + stdlib audit hook(全平台、零第三方依赖)。

    与 `MemoryBackend` 的 InMemoryBackend 同一位置:最低公共线、永远可用、
    任何平台强化都叠在它上面而不是取代它。
    """

    def check_available(self) -> None:
        """通用 subprocess.Popen 全平台可用,无需探测。"""
        return None

    def command(self, request: dict[str, Any], policy: SandboxPolicy) -> list[str]:
        """worker 启动命令:固定为当前解释器,无外部输入拼装。

        强隔离引擎覆写此方法,在列表前加 bwrap / sandbox-exec 与其参数;
        `request` 已带策略与函数坐标,可供参数翻译使用(默认引擎不需要)。
        """
        return [sys.executable, "-m", "mainspring_sandbox.worker"]

    def env(self, policy: SandboxPolicy) -> dict[str, str]:
        """worker 环境:最小维持 + 导入路径 + 白名单透传,其余宿主变量不可见。"""
        env: dict[str, str] = {}
        for key in _BASE_ENV_KEYS_WIN:
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        if os.name != "nt":
            env.setdefault("PATH", "/usr/bin:/bin")
        # PYTHONPATH 继承宿主 sys.path:worker 需要能按坐标 import 回工具所属模块
        env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
        # 字节码缓存会写到代码目录之外,与「写入仅限白名单」口径打架,worker 里直接关掉
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["TMPDIR" if os.name != "nt" else "TEMP"] = tempfile.gettempdir()
        for key in policy.env_allowlist:
            value = os.environ.get(key)
            if value is not None:
                env[key] = value
        return env

    def execute(
        self,
        func: Callable[..., Any],
        kwargs: dict[str, Any],
        policy: SandboxPolicy,
    ) -> Any:
        """单次一进程:spawn worker → 写请求帧 → 等应答帧(墙钟)→ 超时 terminate。

        v1 每次调用一个 worker 进程:隔离最干净,超时 terminate 不必顾虑进程复用状态;
        进程冷启动开销(~百毫秒级)是显式代价,对工具调用频率可接受。
        """
        request = {
            "v": 1,
            "module": func.__module__,
            "qualname": func.__qualname__,
            "args": kwargs,
            "policy": policy.model_dump(mode="json"),
            "main_path": main_module_path(func),
        }
        proc = subprocess.Popen(
            self.command(request, policy),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env(policy),
        )
        return _exchange(proc, request, policy, func.__name__)


def _exchange(
    proc: subprocess.Popen[bytes],
    request: dict[str, Any],
    policy: SandboxPolicy,
    func_name: str,
) -> Any:
    """共享帧管道:所有引擎的应答处理、超时真取消、观测面收口都在这里。"""
    _live_workers.add(proc)
    try:
        try:
            out, err = proc.communicate(
                json.dumps(request, ensure_ascii=True).encode("utf-8") + b"\n",
                timeout=policy.timeout_s,
            )
        except subprocess.TimeoutExpired:
            _terminate(proc)
            raise TimeoutError(
                f"沙箱工具 {func_name} 超时(>{policy.timeout_s}s),worker 已终止"
            ) from None
    finally:
        _live_workers.discard(proc)

    stderr_text = err.decode("utf-8", errors="replace") if err else ""
    if proc.returncode != 0 or not out.strip():
        detail = stderr_text.strip()[-500:] or "worker 无输出"
        raise SandboxError(f"沙箱 worker 异常退出(code={proc.returncode}):{detail}")
    response = json.loads(out.decode("utf-8"))
    if response["ok"]:
        return response["result"]
    error = response["error"]
    raise SandboxError(f"{error['type']}: {error['message']}")


def _terminate(proc: subprocess.Popen[bytes]) -> None:
    """terminate 优先(可被进程优雅处理),宽限 2s 后升级 kill,确保无残留。"""
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()


def main_module_path(func: Callable[..., Any]) -> str | None:
    """`__main__` 中定义的函数:带回宿主脚本路径,worker 侧重放模块再按坐标取函数。

    同包共享的单一事实源:`SubprocessEngine.execute` 用它填请求帧,
    `decorator` 用它判「交互式环境(__main__ 无源文件)」并注册期报错。

    脚本直跑(`python app.py`)时函数 `__module__` 是 `__main__`,worker 里无法直接
    导入——与 multiprocessing spawn 同一类问题,解法也同一纪律:worker 重放宿主脚本
    模块(见 worker._load_main_module)。代价是宿主脚本顶层必须保持 import-only
    (副作用收进 `if __name__ == "__main__"` 保护)。
    """
    if func.__module__ != "__main__":
        return None
    path = getattr(sys.modules.get("__main__"), "__file__", None)
    return str(path) if path else None
