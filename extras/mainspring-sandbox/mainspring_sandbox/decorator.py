"""宿主侧:`@sandboxed` 装饰器(ADR-013 隔离层 / ADR-014 引擎可插拔)。

纪律:

- 帧协议是单行 JSON:宿主写一行请求,worker 必须写一行应答(任何失败路径都不许沉默,
  沉默 = 双向死等);共享实现在 `engine.py::_exchange`,装饰器不重复实现;
- 执行引擎可插拔:`@sandboxed(policy, *, engine=None)` 不传时用 `SubprocessEngine`
  (通用 worker 子进程,全平台零依赖);注入强隔离引擎时只换「进程怎么被启动」,
  注册表 / Hook / 审批 / 帧协议全程无感,零改 core;
- 缺引擎按能力标志纪律在**注册期**(装饰工厂调用时)`check_available()` 显式报错,
  不静默降级到更弱的引擎;
- 跨进程函数定位 = qualname 坐标 + 装饰链解包:worker 导入(或重放)函数所属模块,
  按 `__qualname__` 取属性,再沿 `Tool.func` 与 `__wrapped__` 解包回原函数。
  不用 pickle 引用:装饰器执行时名字往往尚未绑定(`@tool` 还会把名字顶成 Tool
  实例),按引用 pickle 会报「not the same object」;
- 注册期显式报错的四种情况(与 `_build_params_model` 缺注解同哲学:装配即失败):
  1. Tool 实例(叠放顺序反了);2. 异步函数(子进程模型天然同步);
  3. 闭包 / lambda / 局部函数(`__qualname__` 静态判定);
  4. 交互式环境(`__main__` 无源文件)。
  执行期才发现的返回值不可 JSON 序列化,worker 以错误帧回传(无法静态预检)。
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any, TypeVar

from mainspring.tool import Tool

from .engine import SandboxEngine, SubprocessEngine, main_module_path
from .errors import SandboxError
from .policy import SandboxPolicy

__all__ = ["sandboxed"]

F = TypeVar("F", bound=Callable[..., Any])


def sandboxed(policy: SandboxPolicy, *, engine: SandboxEngine | None = None) -> Callable[[F], F]:
    """把同步函数包装成「受限 worker 子进程执行、同签名」的沙箱工具实现。

    装饰器叠放顺序定死:`@tool` 在上(外层)、`@sandboxed(policy)` 在下(内层)——
    装饰器从下往上应用,`@sandboxed` 必须拿到**原函数**而不是 Tool 实例(写反注册期
    显式报错);core 的注册表 / Hook / 审批管道只见一个普通同步 Callable,零感知。

    `engine` 省略时行为与 0.1.0 逐字一致(默认 `SubprocessEngine`);传入自定义引擎时
    由 `SandboxEngine` Protocol 收口,装饰器只调用 `check_available()` 与 `execute()`。
    """
    chosen: SandboxEngine = engine if engine is not None else SubprocessEngine()
    chosen.check_available()  # 注册期能力探测:平台缺引擎立即红,绝不拖到执行时

    def decorate(func: F) -> F:
        if isinstance(func, Tool):
            raise SandboxError(
                "叠放顺序反了:@sandboxed 必须叠在 @tool 内层"
                "(先包装原函数,再由 @tool 变成 Tool);写法:@tool 在上、@sandboxed 在下"
            )
        if inspect.iscoroutinefunction(func) or inspect.isasyncgenfunction(func):
            raise SandboxError(
                f"工具 {func.__name__} 是异步函数,沙箱仅支持同步函数(worker 子进程模型天然同步)"
            )
        # 闭包 / lambda 用 __qualname__ 静态判定:坐标机制要求函数是模块顶层定义
        qualname = getattr(func, "__qualname__", "")
        if "<locals>" in qualname or "<lambda>" in qualname:
            raise SandboxError(
                f"工具 {func.__name__} 不可进入沙箱:函数必须定义在模块顶层"
                "(闭包 / lambda / 局部函数无法被 worker 子进程按坐标定位)"
            )
        if func.__module__ == "__main__" and main_module_path(func) is None:
            raise SandboxError(
                f"工具 {func.__name__} 定义在交互式环境(__main__ 无源文件),"
                "无法进入沙箱:请把工具放到模块文件里"
            )
        # 注解预解析:wrapper 的 __globals__ 指向本模块,PEP 563 字符串注解在
        # functools.wraps 复制后将无法在此解析——趁还在原模块上下文里先解析成真类型,
        # 让下游 `@tool` 的 _build_params_model 拿到与原函数一致的 schema 事实源。
        try:
            resolved_hints = dict(inspect.get_annotations(func, eval_str=True))
        except Exception:  # 前向引用解析不了时退回原始注解,交由 @tool 自己兜底
            resolved_hints = dict(getattr(func, "__annotations__", {}))

        @functools.wraps(func)
        def wrapper(**kwargs: Any) -> Any:
            return chosen.execute(func, kwargs, policy)

        wrapper.__annotations__ = resolved_hints
        return wrapper  # type: ignore[return-value]

    return decorate
