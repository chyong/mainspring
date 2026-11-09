# ADR-014:沙箱引擎可插拔与三档威胁模型

- 状态:已接受(2026-11-09)
- 背景:M7 交付 `extras/mainspring-sandbox` 0.1.0,`@sandboxed(policy)` 用「受限 worker 子进程 +
  stdlib audit hook」提供隔离。核查后确认三件事:
  1. audit hook 的检查点在 **Python 层**,拦得住纯 Python 代码,拦不住 C 扩展 / ctypes 直接走
     libc,因此是「防误伤」而非「防恶意」;ADR-013 已如实登记,但未把这条边界提升为策略选择。
  2. `decorator.py::_run_in_worker` 把「启动子进程」写死在装饰器里,没有引擎扩展位——与
     `MemoryBackend` 留给 pg / redis 的扩展位不同,接任何成熟引擎都要改装饰器本体。
  3. 市面候选形态各异,**没有一个是可直接嵌入的库**:`bubblewrap` 是 Linux CLI;
     `seatbelt / sandbox-exec` 是 macOS 系统工具;`runtm-sandbox` 是 CLI + 云控制面内部分包
     (账号 / API key / 自动装依赖 / 会话与部署生命周期);Anthropic `sandbox-runtime` 官方是
     Node 包,Python 版为第三方 port(Beta Research Preview,运行时要起 HTTP/SOCKS 代理进程);
     `pybubble` 明示「防误伤不防恶意、无长期维护承诺」;`vsbox` 是 venv 级不是工具级;
     `llm-sandbox` 的 Windows 后端是 experimental。
- 决策(威胁模型三档全覆盖,但按档分层交付,不混成一个引擎):

  | 档 | 目标 | 引擎 | 检查点 | 平台 |
  |---|---|---|---|---|
  | ① 防误伤 | LLM 误删文件、工具跑飞 | `SubprocessEngine`(现有实现) | Python audit hook | 全平台 |
  | ② 防恶意 | 工具代码主动逃逸 / 提权 | `BwrapEngine` / `SeatbeltEngine` | 内核 namespace / MAC | Linux / macOS |
  | ③ 任意代码 | 跑 LLM 生成的不可信代码 | `MicroVMEngine`(v2 规划位) | 独立 guest 内核 | 生产 Linux |

  1. **契约面不动**:`SandboxPolicy` 一字不改,仍是唯一策略事实源;`@sandboxed` 的签名、
     叠放契约(`@tool` 在上)、同签名承诺、注册期三类报错全部保留。
  2. **新增唯一改动点 = `SandboxEngine` Protocol**:`check_available()` 注册期能力探测
     + `execute(func, kwargs, policy) → 结果`,契约三条——超时 terminate 真取消、
     错误以帧回传(「必须应答」纪律,F1 教训)、参数与返回值可 JSON 序列化。
     `__main__` 脚本重放路径由实现自行从 func 推导,**不进契约**;共享帧管道
     (`_exchange`:请求帧 / 应答帧 / 超时收口 / `_live_workers` 观测面)只有一份实现,
     引擎差异收口在 `command(request, policy)` 与 `env(policy)` 两个可覆写钩子。
     现有实现降为 `SubprocessEngine`,**默认引擎**,保证 Windows 开发机 + CI 全程禁网 +
     零第三方依赖的默认路径不破;强隔离引擎继承它只覆写 `command()` 即可。
  3. **强隔离引擎只做「启动命令前缀 + 策略翻译」**:worker 的 stdin/stdout 单行 JSON 帧协议
     完全复用,不重写、不引第三方 Python 库。bwrap / sandbox-exec 是**可选系统 CLI**,不进
     `pyproject.toml` 必装项;缺引擎按能力标志纪律在**注册期**显式报 `UnsupportedEngine`,
     不静默降级到更弱的引擎(与 M2「硬需求缺在发请求前」同哲学)。
  4. **`runtm-sandbox` 不接入**:它是应用不是库,需要的 API key / 网络 / 部署生命周期与
     CI 禁网红线及依赖红线冲突;它的 `GuardrailsConfig` 与 srt 的双层策略语义
     (`allow_write` / `deny_write` / `deny_read` / `allowed_domains`)只作**设计参考**,不作依赖。
  5. **策略语义的不对称必须显式登记,不许静默放宽**:
     - `allow_network` 是布尔;bwrap 只有 `--unshare-net`(全禁)/ 不 unshare(全放),
       做不了域名白名单。若未来要域名级控制,必须新增策略字段并让默认引擎明确报不支持,
       不得悄悄把 `allow_network=False` 映射成「放行」。
     - `paths` 在默认引擎是「写白名单 + 读放行解释器代码区」;在 bwrap 是「挂载可见性
       白名单」(宿主其余文件树根本不存在)。这是**收紧**(更强的隔离),可接受,
       但指南页必须写明两个引擎的读语义不等价。
     - `cpu_seconds` / `memory_mb` 在默认引擎是 POSIX rlimit 尽力而为;bwrap 侧用
       `--rlimit` 或留给 cgroup,无环境静默跳过,不假装生效。
  6. **③ 任意代码归 v2,不进 M8 默认路径**:microVM / 容器属部署层,需要 Docker daemon 或
     KVM,与「外挂零第三方依赖」及本机 Windows 环境冲突。M8 只保留 `MicroVMEngine`
     规划位与部署指南章节,**不写实现、不勾真机验收**。
  7. **真机验收按平台如实标注**:CI 矩阵已有 ubuntu + windows 两格。bwrap 真机拦截只能在
     ubuntu 格验证(且需 runner 预装 bwrap 与可用 user namespace),macOS seatbelt 无 CI 格,
     Windows 无 bwrap。环境凑不齐的验收**不勾选**,按看板惯例注明「待补 + 为什么值得单独跑」;
     命令拼装的正确性由 mock 契约用例覆盖(同 MockTransport 覆盖云端路径的做法)。

- 后果:
  - core 零改动:`Tool.func` 仍是不透明 Callable,公开 API 快照(顶层 20 符号 + 16 模块
    `__all__`)不变;外挂新增导出不进 core 快照,但需 import-linter 契约与目录一致性用例盯住。
  - 20 条沙箱契约用例**升格为「引擎一致性测试集」**:任何引擎接进来跑同一套,
    行为不一致即红;新增引擎不得另起一套断言。
  - 外挂版本 0.2.0(新增可选引擎,默认行为与 0.1.0 逐字一致,无破坏性改名);
    core 版本仍不动。
  - 已知限制新增两条进指南页:① `allow_network` 在强隔离引擎下是「全禁 / 全放」二值,
    无域名白名单;② 两个引擎的读语义不等价(bwrap 是可见性白名单,更严)。
