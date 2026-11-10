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
"""
