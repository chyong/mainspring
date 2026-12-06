# mainspring-sandbox

工具执行隔离外挂(M7/M8):`@sandboxed` 把同步工具放进受限 worker 子进程执行,超时真取消;
core 的注册表、Hook 与审批管道只看到一个普通函数。

## 安装

```bash
pip install mainspring-sandbox
```

## 用法

```python
from mainspring import tool
from mainspring_sandbox import SandboxPolicy, sandboxed

@tool
@sandboxed(SandboxPolicy())
def run_python(code: str) -> str:
    ...
```

装饰器顺序固定:`@tool` 在外层、`@sandboxed` 在内层;函数必须定义在模块顶层——worker 按
模块名 + `__qualname__` 定位原函数。

三档引擎:`SubprocessEngine`(全平台,用户态 audit hook)、`BwrapEngine`(Linux namespace)、
`SeatbeltEngine`(macOS sandbox);引擎不可用时注册期显式报错,不静默降级。
Windows 另有 `WindowsJobEngine`,进程树随主进程退出一起回收。

mainspring 工作区成员,与 [core](https://github.com/mainspring-dev/mainspring) 同源。MIT。
