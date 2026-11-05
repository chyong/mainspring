"""worker 子进程入口:`python -m mainspring_sandbox.worker`。

单请求进程:读一行请求帧 → 应答一行结果帧 → 退出。执行顺序刻意安排:

1. 先 dup 出真实 stdout 作为帧通道,再把 fd 1 重定向到 stderr——工具函数里的
   print() / 日志不会再污染帧流(MCP stdio 同款纪律);
2. 按 (module, attr) 坐标定位原函数(`__main__` 先重放宿主脚本,见下),随后安装
   audit hook——工具自身依赖的模块导入与定位属装配,不该被数据策略拦截;
3. 资源上限(POSIX rlimit,尽力而为)在定位函数前生效,覆盖整个执行窗口;
4. 「必须应答」:任何失败路径(定位失败、策略违规、返回值不可序列化、函数抛异常)
   都写一行错误帧再退出,沉默 = 宿主双向死等(F1 教训)。

读 / 写白名单语义(policy.py 的口径,此处是执行点):

- **写**(`open` 写标志位 + os.* 变更类事件)只允许 `policy.paths` 白名单内;
- **读**放行白名单 + 解释器代码区(sys.path 下的真实目录),其余拒绝——
  延迟 import 要读 site-packages 属正当需求,而用户数据文件(密钥等)不在其中;
- 网络(`socket.*`)默认全禁,`allow_network=True` 才放行;
- `subprocess.Popen` 一律拒绝:沙箱里再起进程 = 隔离承诺作废。
"""

from __future__ import annotations

import importlib
import json
import os
import runpy
import sys
import types
from typing import Any

from mainspring.tool import Tool

from .errors import SandboxViolation

# os.* 变更类事件:第一个参数(或 rename 的 src/dst 两个参数)按写白名单检查
_MUTATION_EVENTS = frozenset(
    {
        "os.remove",
        "os.rename",
        "os.replace",
        "os.mkdir",
        "os.rmdir",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.utime",
        "os.symlink",
        "os.link",
    }
)

# socket 系事件:网络开关的作用面
_NETWORK_EVENTS = frozenset(
    {
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",
        "socket.sethostname",
    }
)

# open() 的写语义标志位(O_RDONLY=0 不含任何位,天然判为读)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def main() -> None:
    """帧协议主流程:单行请求进、单行应答出,任何路径都不许沉默。"""
    raw = sys.stdin.buffer.readline()
    if not raw:
        return
    frame_fd = os.dup(1)
    os.dup2(2, 1)  # 帧通道另存;此后 print() / 日志全部引流到 stderr
    try:
        request = json.loads(raw)
        policy = request["policy"]
        _apply_rlimits(policy)
        func = _locate_function(request)
        kwargs = request["args"]
        hook = _make_audit_hook(policy)
    except Exception as exc:
        _respond_error(frame_fd, type(exc).__name__, str(exc))
        return
    sys.addaudithook(hook)
    try:
        value = func(**kwargs)
        _respond_result(frame_fd, value)
    except Exception as exc:
        _respond_error(frame_fd, type(exc).__name__, str(exc))


# ------------------------------------------------------------------ 函数定位


def _locate_function(request: dict[str, Any]) -> Any:
    """按 qualname 定位原函数:`Tool.func` → `__wrapped__` 沿装饰链解包。

    宿主的叠放形态决定模块属性是什么,解包链全覆盖:
    - 函数式 `tool(sandboxed(p)(f))`:模块属性仍是原函数,一击即中;
    - 装饰器式 `@tool @sandboxed def f`:模块属性是 Tool(func=wrapper(__wrapped__=原函数));
    worker 侧重放与导入都发生在 audit hook 之前:工具自身代码与其依赖的导入属装配,
    不受数据策略拦截。
    """
    module_name = request["module"]
    if module_name == "__main__" and request.get("main_path"):
        module = _load_main_module(request["main_path"])
    else:
        module = importlib.import_module(module_name)
    obj: Any = module
    for part in request["qualname"].split("."):
        obj = getattr(obj, part)
    if isinstance(obj, Tool):  # @tool 在外:Tool.func 是沙箱 wrapper
        obj = obj.func
    wrapped = getattr(obj, "__wrapped__", None)  # 沙箱 wrapper.__wrapped__ 是原函数
    if wrapped is not None:
        obj = wrapped
    return obj


def _load_main_module(path: str) -> types.ModuleType:
    """重放宿主脚本模块并挂到 `sys.modules["__main__"]`,返回该模块。

    两个纪律,都是 multiprocessing spawn 的同款问题同款解:

    1. 以别名 `__sbx_main__` 执行宿主脚本(等价 spawn 的 `__mp_main__`):若直接以
       `__main__` 名义加载,宿主的 `if __name__ == "__main__"` 保护会在 worker 里
       成立,主流程被重复执行(递归 spawn,表现为工具调用神秘卡死);
    2. 加载后把结果挂到 `sys.modules["__main__"]`:坐标定位与全局名字解析都走这个键。
    代价是宿主脚本顶层必须保持 import-only(副作用收进 main guard),否则会在这里
    被重复执行。
    """
    content = runpy.run_path(path, run_name="__sbx_main__")
    module = types.ModuleType("__main__")
    module.__dict__.update(content)
    module.__file__ = path
    sys.modules["__main__"] = module
    return module


# ------------------------------------------------------------------ 审计钩子


def _make_audit_hook(policy: dict[str, Any]) -> Any:
    """按策略构建 audit hook:写白名单 / 读代码区白名单 / 网络开关 / 禁子进程。"""
    write_roots = [os.path.normcase(os.path.realpath(p)) for p in policy.get("paths") or ()]
    read_roots = list(write_roots) + _interpreter_read_roots()

    def _require_path(path: Any, action: str, roots: list[str]) -> None:
        if path is None or isinstance(path, int):
            return  # fd 操作无路径可查
        resolved = os.path.normcase(os.path.realpath(os.fspath(path)))
        for root in roots:
            if resolved == root or resolved.startswith(root + os.sep):
                return
        raise SandboxViolation(f"沙箱策略拦截{action}:{path} 不在允许范围内")

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event == "open":
            path, mode, flags = args
            is_write = (isinstance(flags, int) and bool(flags & _WRITE_FLAGS)) or (
                isinstance(mode, str) and any(ch in mode for ch in "wax+")
            )
            _require_path(
                path, "写文件" if is_write else "读文件", write_roots if is_write else read_roots
            )
        elif event in _MUTATION_EVENTS:
            for candidate in args[:2]:
                if isinstance(candidate, (str, bytes, os.PathLike)):
                    _require_path(candidate, "文件变更", write_roots)
        elif event in _NETWORK_EVENTS and not policy.get("allow_network"):
            raise SandboxViolation(f"网络已被沙箱策略禁用({event})")
        elif event == "subprocess.Popen":
            raise SandboxViolation("沙箱内禁止再起子进程")

    return hook


def _interpreter_read_roots() -> list[str]:
    """解释器代码区:sys.path 下的真实目录(stdlib / site-packages / 工程代码)。

    延迟 import 的正当读取全部落在这些目录内;宿主的用户数据目录不在此列,
    读不到即被拦——这正是「读密钥」一类威胁的防线。
    """
    roots: list[str] = []
    for candidate in (*sys.path, sys.base_prefix, sys.prefix):
        if not candidate:
            continue
        try:
            resolved = os.path.normcase(os.path.realpath(candidate))
        except OSError:  # 不可解析的路径项( zip 包外的怪值 )直接跳过
            continue
        if os.path.isdir(resolved) and resolved not in roots:
            roots.append(resolved)
    return roots


# ------------------------------------------------------------------ 资源上限


def _apply_rlimits(policy: dict[str, Any]) -> None:
    """POSIX rlimit 尽力而为:无 resource 模块(Windows)或设失败都静默跳过。

    这层是纵深防御,不是承诺面——承诺面是「通用子进程 + 墙钟 + terminate」,
    墙钟由宿主侧把关,无论 rlimit 是否生效都成立(ADR-013 口径)。
    """
    try:
        import resource
    except ImportError:
        return
    limits: list[tuple[int, tuple[int, int]]] = []
    cpu = policy.get("cpu_seconds")
    if cpu is not None:
        seconds = int(cpu)
        limits.append((resource.RLIMIT_CPU, (seconds, seconds + 1)))
    memory_mb = policy.get("memory_mb")
    if memory_mb is not None:
        bytes_limit = memory_mb * 1024 * 1024
        limits.append((resource.RLIMIT_AS, (bytes_limit, bytes_limit)))
    for res, (soft, hard) in limits:
        try:
            resource.setrlimit(res, (soft, hard))
        except (ValueError, OSError):  # 平台不支持该资源 / 超过硬上限:尽力而为
            continue


# ------------------------------------------------------------------ 应答帧


def _respond_result(frame_fd: int, value: Any) -> None:
    try:
        payload = json.dumps({"ok": True, "result": value}, ensure_ascii=True)
    except TypeError as exc:
        _respond_error(frame_fd, "TypeError", f"返回值不可 JSON 序列化:{exc}")
        return
    _write_frame(frame_fd, payload)


def _respond_error(frame_fd: int, error_type: str, message: str) -> None:
    payload = json.dumps(
        {"ok": False, "error": {"type": error_type, "message": message}},
        ensure_ascii=True,
    )
    _write_frame(frame_fd, payload)


def _write_frame(frame_fd: int, payload: str) -> None:
    os.write(frame_fd, payload.encode("utf-8") + b"\n")
    os.close(frame_fd)


if __name__ == "__main__":
    main()
