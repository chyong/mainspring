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

## 引擎选择:三档威胁模型(ADR-014)

`@sandboxed(policy)` 不传 `engine` 时用的是默认引擎;三档威胁模型决定要不要换引擎:

| 档 | 要防什么 | 引擎 | 检查点 | 平台 | 状态 |
|---|---|---|---|---|---|
| ① 防误伤 | LLM 误删文件、工具跑飞 | `SubprocessEngine`(默认) | Python audit hook | 全平台 | 已交付,零依赖 |
| ② 防恶意 | 工具代码主动逃逸 / 提权 | `BwrapEngine` / `SeatbeltEngine` | 内核 namespace / TrustedBSD MAC | Linux / macOS | 命令层已交付,**真机拦截待补** |
| ② 防恶意(Windows) | 子进程树失控 / fork 炸弹 / 孤儿泄漏 | `WindowsJobEngine` | 内核 Job Object(KILL_ON_JOB_CLOSE) | Windows 10+ | 已交付,本机真机验收 |
| ③ 任意代码 | 跑 LLM 生成的不可信代码 | `MicroVMEngine`(v2 规划位) | 独立 guest 内核 | 生产 Linux | **不写实现**,见下方 v2 路线 |

默认引擎的检查点在 Python 层,挡得住纯 Python 代码,挡不住 C 扩展 / ctypes 直接走
libc。②档把检查点下沉到内核,这才是「防恶意」的边界。**别把①档当安全边界用。**

```python
from mainspring_sandbox import BwrapEngine, SandboxPolicy, sandboxed

@tool
@sandboxed(POLICY, engine=BwrapEngine())
def write_report(path: str, text: str) -> str:
    """把报告写入 workspace(内核级隔离执行)。"""
```

`SandboxPolicy` 一字不改,worker 的帧协议也不变:强隔离引擎只是给同一个 worker
启动命令加了 bwrap / sandbox-exec 前缀。平台缺引擎时**注册期**抛 `UnsupportedEngine`,
绝不静默降级到更弱的引擎(与 M2 能力标志同一纪律)。

### Windows:Job Object 进程树熔断(attach/release 句柄型引擎)

bwrap / seatbelt 都是 POSIX 阵营;Windows 的 `cmd /c` 只能整串执行,**没有前缀形态**,
前缀型强隔离引擎在 Windows 上无法落地。`WindowsJobEngine` 换了一条路——不改造启动
命令,而是改造进程的生命周期约束:

- 命令执行工具 Popen 之后经可选 **`attach(proc)`** 钩子把子进程挂进 Job Object
  (KILL_ON_JOB_CLOSE + 活动进程数上限 + 进程内存上限,均可配置);
- 命令生命周期结束(正常退出或超时杀)时统一 **`release(handle)`** 关句柄——
  树内残留进程被**内核强杀**,「孙进程持有 stdout 导致 `communicate()` 挂死、
  `taskkill /T` 收不干净」的经典泄漏由内核兜底;
- ctypes 纯 stdlib 零第三方依赖;Windows 10+ 支持嵌套 job(宿主已在 job 内时
  assign 仍可用);真失败(如 OpenProcess 被拒)抛 `UnsupportedEngine`,不静默降级。

装配接线:dev server(`python -m mainspring_server`)在 Windows 上自动选 Job 档
(POSIX 保持 `SubprocessEngine`);编码 CLI `--engine job` 显式选。这是**进程树熔断**
(失控约束),不是文件系统笼子——Windows 上文件级隔离需要 AppContainer,另算代价。

### 平台能力矩阵

| 平台 | ① 默认 | ② Bwrap | ② Seatbelt | ② Job Object | 说明 |
|---|---|---|---|---|---|
| Windows | 可用 | 不可用 | 不可用 | **可用**(dev server 自动选) | 进程树熔断;文件级隔离需 AppContainer,未交付 |
| Linux | 可用 | 需 `bwrap` + user namespace | 不可用 | 不可用 | CI ubuntu 格具备条件时可补真机验收 |
| macOS | 可用 | 不可用 | 需 `sandbox-exec` | 不可用 | CI 无 macOS 格,profile `allow` 集合未真机调通 |

### 策略语义差异(不许静默放宽)

1. **网络只有二值**:`allow_network` 是布尔,bwrap 侧映射为 `--unshare-net`(全禁)
   或不 unshare(全放),seatbelt 侧为 `(deny network*)` / `(allow network*)`。
   **没有域名级白名单**,别以为写了域名就能过滤;需要域名级控制得先扩策略模型,
   并让不支持的引擎显式报错。
2. **读语义不等价**:默认引擎是「写白名单 + 读放行白名单及解释器代码区」;
   bwrap 是**挂载可见性白名单**,宿主其余文件树在笼内根本不存在。这是收紧(更严),
   但跨引擎迁移工具时要知道两边能读到的东西不一样。
3. **资源上限**:`cpu_seconds` / `memory_mb` 仍由 worker 内 POSIX rlimit 尽力而为,
   Windows 静默跳过;强隔离引擎不重复实现,不假装生效。

### 真机验收状态(如实登记)

- **Windows Job Object 真机验收:已交付**(开发机 Windows 实测)。release 后
  `ping -n 60` 的进程树 5s 内被内核收掉(wait 不超时);run_command 正常路径 /
  超时路径经 attach 钩子真跑验收(测试文件在 Windows 上整文件真跑,非 Windows skip)。
- **Linux bwrap 真机拦截:待补**。需 Linux runner 预装 `bwrap` 且 user namespace 可用。
  值得单独跑的理由:mock 只能证明命令拼装正确,证明不了内核真拦住了越权 open/connect
  (M7 的教训是单测形态永远踩不到实跑 bug)。复跑命令:
  `uv run python scripts/smoke_sandbox_bwrap.py`(先探测能力,具备才真跑)。
- **macOS seatbelt 真机拦截:待补**。CI 无 macOS 格,且 deny-default profile 的
  `allow` 集合(mach-lookup / sysctl 等 Python 启动必需项)尚未在真机调通。
  **在调通前不承诺该引擎可用于防恶意场景。**

## 超时:进程可杀,线程不可杀

core 对同步工具的超时是 `asyncio.wait_for(asyncio.to_thread(...))`——超时后**放弃等待**,
但线程会跑到自然结束(Python 线程无抢占终止)。沙箱工具的超时是 terminate 子进程:
进程可杀,**超时即真取消**。两层墙钟建议配成 `policy.timeout_s <= ToolSpec.timeout`:
沙箱层先到期,core 层兜底。

## 序列化边界

子进程执行的代价:参数与返回值必须可 JSON 序列化。函数本身按 **qualname 坐标 +
装饰链解包**跨进程定位(`@tool` 会把模块名顶成 Tool 实例,pickle 引用会失败),
因此必须是模块顶层函数。装配即检验,不拖到执行时:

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

## v2 路线:③ 任意代码档

②档再强也是**共享宿主内核**:namespace / seccomp 收窄了系统调用面,但对真正对抗性
代码(内核漏洞、侧信道)不构成硬件边界。跑 LLM 生成的任意代码需要独立 guest 内核:

| 方案 | 隔离面 | 启动量级 | 前置条件 |
|---|---|---|---|
| microVM(microsandbox / Firecracker / Kata) | 独立 Linux guest 内核 + KVM | ~100–200 ms | 需 `/dev/kvm`,属部署层 |
| gVisor(`runsc`) | 用户态内核重实现 syscall | 秒级 | 有 syscall 兼容性缺口 |
| Docker + 严格限制 | 共享宿主内核 | 1–3 s | 三者中最弱,只防误伤 + 资源隔离 |

这些都需要 Docker daemon 或 KVM,与「外挂零第三方依赖」及本机 Windows 环境冲突,
因此**不进 `mainspring-sandbox` 默认路径**:`SandboxEngine` 只保留 `MicroVMEngine`
规划位,**不写实现、不注册、不导出**。真正要上时走部署层,最小配置示意(v2 未实现):

```yaml
# docker-compose.sandbox.yml —— 示意,不是本仓库已交付代码
services:
  tool-runner:
    image: python:3.12-slim
    user: "65534:65534"
    read_only: true
    network_mode: none
    security_opt: ["no-new-privileges:true"]
    mem_limit: 512m
    pids_limit: 64
    cpus: 1.0
    tmpfs: ["/tmp:size=100M"]
```

**真机验收:待补**——需具备 KVM / Docker 的 Linux 主机。为什么值得单独跑:②档共享
宿主内核,对真正对抗性代码不构成硬件边界,只有 microVM 才成立;而配置写对没写对
只能靠真机跑出来,**文档不构成验收**。在补齐之前,③档只是一条明确写下来的出口,
不是能力承诺。
