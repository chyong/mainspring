"""宿主侧:@sandboxed 装饰器与 worker 子进程的驱动。

纪律(对齐 MCP stdio 帧协议与 F1「服务端反问必须应答」的教训):

- 帧协议是单行 JSON:宿主写一行请求,worker 必须写一行应答(任何失败路径都不许沉默,
  沉默 = 双向死等);worker 异常退出(无应答)由宿主侧按 returncode 兜底转 SandboxError;
- 超时 = terminate 子进程(真取消):Python 线程不可杀,进程可杀——这是沙箱外挂对
  core「超时只是放弃等待」已知限制的直接补齐;terminate 后仍有残留则升级 kill;
- `_live_workers` 是进程观测面:契约用例靠它断言「超时后无残留 worker」;
- 跨进程序列化边界:参数与返回值必须可 JSON 序列化;函数本身必须可 pickle
  (模块级函数),闭包 / lambda / 异步函数在**注册期**显式报错,不拖到执行时才炸。
"""

from __future__ import annotations

import base64
import functools
import inspect
import json
import os
import pickle
import subprocess
import sys
import tempfile
from collections.abc import Callable
from typing import Any, TypeVar

from .errors import SandboxError
from .policy import SandboxPolicy

__all__ = ["sandboxed"]

F = TypeVar("F", bound=Callable[..., Any])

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


def sandboxed(policy: SandboxPolicy) -> Callable[[F], F]:
    """把同步函数包装成「受限 worker 子进程执行、同签名」的沙箱工具实现。

    装饰器叠放顺序定死:`@sandboxed(policy)` 在 `@tool` **之外**,包装的是原函数
    而不是 Tool 实例——core 的注册表 / Hook / 审批管道只见一个普通同步 Callable,
    零感知,零改 core。

    注册期显式报错的三种情况(与 `_build_params_model` 缺注解同哲学:装配即失败,
    不拖到执行时):
    1. 异步函数:子进程模型天然同步,异步工具请勿入沙箱;
    2. 不可 pickle(闭包 / lambda / 局部函数):worker 无法按引用导入;
    3. 执行期才发现的返回值不可 JSON 序列化,worker 以错误帧回传(无法静态预检)。
    """

    def decorate(func: F) -> F:
        if inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func):
            raise SandboxError(
                f"工具 {func.__name__} 是异步函数,沙箱仅支持同步函数(worker 子进程模型天然同步)"
            )
        try:
            payload = pickle.dumps(func)  # 引用 pickle:模块级函数可过,闭包即红
        except (pickle.PicklingError, TypeError, AttributeError) as exc:
            raise SandboxError(
                f"工具 {func.__name__} 不可进入沙箱:函数必须可 pickle"
                "(请使用模块级函数,闭包 / lambda 不支持):{exc}".format(exc=exc)
            ) from exc
        # 注解预解析:wrapper 的 __globals__ 指向本模块,PEP 563 字符串注解在
        # functools.wraps 复制后将无法在此解析——趁还在原模块上下文里先解析成真类型,
        # 让下游 `@tool` 的 _build_params_model 拿到与原函数一致的 schema 事实源。
        try:
            resolved_hints = dict(inspect.get_annotations(func, eval_str=True))
        except Exception:  # 前向引用解析不了时退回原始注解,交由 @tool 自己兜底
            resolved_hints = dict(getattr(func, "__annotations__", {}))

        @functools.wraps(func)
        def wrapper(**kwargs: Any) -> Any:
            return _run_in_worker(func, policy, payload, kwargs)

        wrapper.__annotations__ = resolved_hints
        return wrapper  # type: ignore[return-value]

    return decorate


def _run_in_worker(
    func: Callable[..., Any],
    policy: SandboxPolicy,
    payload: bytes,
    kwargs: dict[str, Any],
) -> Any:
    """单次一进程:spawn worker → 写请求帧 → 等应答帧(墙钟)→ 超时 terminate。

    v1 每次调用一个 worker 进程:隔离最干净,超时 terminate 不必顾虑进程复用状态;
    进程冷启动开销(~百毫秒级)是显式代价,对工具调用频率可接受。
    """
    request = {
        "v": 1,
        "fn": base64.b64encode(payload).decode("ascii"),
        "args": kwargs,
        "policy": policy.model_dump(mode="json"),
    }
    proc = subprocess.Popen(  # 命令固定为当前解释器,无外部输入拼装
        [sys.executable, "-m", "mainspring_sandbox.worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_worker_env(policy),
    )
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
                f"沙箱工具 {func.__name__} 超时(>{policy.timeout_s}s),worker 已终止"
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


def _worker_env(policy: SandboxPolicy) -> dict[str, str]:
    """构造 worker 环境:最小维持 + 导入路径 + 白名单透传,其余宿主变量不可见。"""
    env: dict[str, str] = {}
    for key in _BASE_ENV_KEYS_WIN:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    if os.name != "nt":
        env.setdefault("PATH", "/usr/bin:/bin")
    # PYTHONPATH 继承宿主 sys.path:worker 需要能按引用 import 回工具所属模块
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
