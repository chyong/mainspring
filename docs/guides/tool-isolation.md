# 专题:工具执行隔离

core 的工具层回答两个问题:**能不能跑**(白名单)与**该不该跑**(Hook 裁决与 HITL
审批)。但「批准执行」不等于「执行无害」——被批准的工具函数默认在**宿主进程内**运行,
拥有与主程序完全相同的权限。`mainspring-sandbox` 外挂补上第三层:**能干什么**(隔离)。

## 三层边界一张表

| 层 | 机制 | 回答的问题 | 失败形态 | 所在位置 |
|---|---|---|---|---|
| 白名单 | `allowed_tools` / `PermissionHook` 名单 | 能不能跑 | 未注册工具 → `is_error` 回填 | core |
| 裁决与审批 | Hook 三态 + `require_approval` | 该不该跑 | deny 拒绝 / 审批挂起等人工 | core |
| 沙箱 | `@sandboxed(policy)` 子进程执行 | 能干什么 | 策略违规在系统调用前被拦截 | 外挂 |

三层各管一段,互不替代:**白名单挡不住「已注册工具干坏事」;审批是人的判断,批准之后
执行仍是全权限;沙箱不判断意图,只圈定执行时的能力边界**。高危工具的完整姿势是三层叠加:
白名单收窄 + 审批确认 + 沙箱兜底。

## 快速上手

```bash
uv add mainspring-sandbox   # 或 pip install mainspring-sandbox
```

```python
from mainspring.tool import tool
from mainspring_sandbox import SandboxPolicy, sandboxed

POLICY = SandboxPolicy(
    paths=("./workspace",),        # 写只允许 workspace 目录内
    allow_network=False,           # 禁网:socket 在系统调用前被拦
    env_allowlist=("DATA_DIR",),   # 其余环境变量对工具不可见
    timeout_s=10.0,                # 墙钟:超时 terminate 子进程
)

@tool                 # @tool 在上(外层):把沙箱包装后的函数变成 Tool
@sandboxed(POLICY)    # @sandboxed 在下(内层):先包装原函数
def write_report(path: str, text: str) -> str:
    """把报告写入 workspace(沙箱执行)。"""

@tool                 # 同一函数,进程内执行(对照)
def write_report_unsafe(path: str, text: str) -> str:
    """把报告写入任意路径(无隔离)。"""
```

叠放顺序定死:**`@tool` 在上、`@sandboxed` 在下**。装饰器从下往上应用,`@sandboxed`
必须拿到原函数;写反了(收到 Tool 实例)会在注册期显式报错。

对注册表、Hook、审批管道而言,沙箱工具就是一个普通同步函数——**零改 core**,
行为与进程内工具完全一致(参数校验、结果包裹、超时回填同构)。

## 策略语义

`SandboxPolicy` 字段与口径:

| 字段 | 语义 | 兜底行为 |
|---|---|---|
| `paths` | 写白名单:写入仅限列出的路径(含子路径);读放行白名单 + 解释器代码区 | 白名单外写入 / 读用户数据文件 → 拦截 |
| `allow_network` | worker 内 socket 总开关,默认 `False` | 连接 / 解析在系统调用前被拒 |
| `env_allowlist` | 宿主环境变量透传名单 | 名单外变量对工具不可见(防密钥泄漏) |
| `timeout_s` | worker 墙钟 | **terminate 子进程(真取消,无残留)** |
| `cpu_seconds` / `memory_mb` | POSIX rlimit,尽力而为 | Windows 无此机制,静默跳过 |

执行点是 Python 标准库的 audit hook——拦截发生在**系统调用之前**,被拒的文件写入
根本不会落盘。延迟 import 需要读 site-packages 属正当需求,读白名单因此放行解释器
代码区;用户数据文件(密钥、凭据)不在其中,读不到。

## 超时:进程可杀,线程不可杀

core 对同步工具的超时是 `asyncio.wait_for(asyncio.to_thread(...))`——超时后**放弃等待**,
但线程会跑到自然结束(Python 线程无抢占终止)。沙箱工具的超时是 terminate 子进程:
进程可杀,**超时即真取消**。两层墙钟建议配成 `policy.timeout_s <= ToolSpec.timeout`:
沙箱层先到期,core 层兜底。

## 序列化边界

子进程执行的代价:参数与返回值必须可 JSON 序列化,函数本身必须可 pickle
(模块级函数)。装配即检验,不拖到执行时:

- 闭包 / lambda / 异步函数 → **注册期** `SandboxError`(显式报错);
- 返回值不可序列化(如 `object()`)→ 执行期错误帧回传,转 `is_error` 给模型。

## 已知限制(ADR-013,如实登记)

1. **进程内同步工具的超时只是「放弃等待」**:线程不可杀,会跑到自然结束——
   需要真取消的工具必须走沙箱;
2. **工具输出无长度截断**:`_stringify` 原样返回,靠上下文压缩兜底;
3. **审批不是沙箱**:`require_approval` 批准后执行仍是全权限,containment 靠本外挂;
4. `os.listdir` / stat 等元数据操作不在拦截面内;rlimit 是纵深防御不是承诺面;
   承诺面 = **通用子进程 + 墙钟 + terminate**(全平台一致,契约用例只守这条)。

## 完整示例

`examples/sandbox_demo.py`:同一组文件读写工具进程内 vs 沙箱对照、超时真取消、
网络拦截,零 API 成本直接运行:

```bash
uv run python examples/sandbox_demo.py
```
