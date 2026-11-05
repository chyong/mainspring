# ADR-013:工具执行隔离——管控进 core,沙箱走外挂

- 状态:已接受(2026-11-05)
- 背景:工具执行只有管控层没有隔离层。T2 已交付白名单(`allowed_tools`)、Hook 三态裁决
  (`pre_tool_use` allow / deny / require_approval)与 HITL 审批挂起,但工具函数在**宿主进程内**
  执行(异步直接 `await`、同步 `asyncio.to_thread`),拥有全宿主权限:文件读写、网络、环境
  变量、起子进程,框架层一概不拦。且「不做沙箱」此前没有任何决策记录(全仓 grep「沙箱 /
  sandbox / 进程隔离」零命中)——与 ADR-002 当初的 `MemoryStore` 命名漂移同类:静默能力缺口。
- 决策:
  - **v1 现状即边界,并且把边界写下来**:core 提供「能不能跑」的管控,不提供「能干什么」的
    隔离。与 pydantic-ai / OpenAI Agents SDK / LangGraph 的 core 基线一致(它们同样只提供
    hook / permission 层;Claude Code 的沙箱是应用层特性,不在框架 core)。
  - **core 永不引入平台特定沙箱机制**(Linux namespace / seccomp、Windows Job Object、Docker):
    直接违反「core 依赖只有 pydantic + httpx」红线(M-1)。
  - **隔离的扩展位是现成的**:`Tool.func` 对注册表与执行管道是不透明 `Callable`。外挂
    `mainspring-sandbox`(看板 M7,ADR-012 同款组合思路)提供 `@sandboxed(policy)` 装饰器,
    把函数替换成「受限 worker 子进程执行、同签名」的包装,注册表 / Hook 管道 / 审批全程无感,
    零改 core——与 `MemoryBackend` 留给 pg / redis 的 v2 扩展位同一模式。
  - **已知限制如实登记**(调用方不该误判的三件事):
    1. 超时对进程内同步工具只是「放弃等待」:`asyncio.wait_for(asyncio.to_thread(...))` 超时后
       线程**不可杀**,会跑到自然结束(Python 线程无抢占终止);子进程执行是唯一正解
       (terminate 即真取消),这是沙箱外挂的独立价值之一;
    2. 工具输出无长度截断(`_stringify` 原样返回),靠上下文压缩兜底;
    3. 审批(require_approval)是人的判断,不是 containment——批准之后执行仍全权限。
- 后果:沙箱成为看板 M7 外挂卡(`extras/mainspring-sandbox`);「超时 ≠ 停止」进工具设计纪律
  文档,防调用方误判;子进程执行的代价是跨进程序列化边界——工具参数与返回值必须可 JSON
  序列化,不可序列化的工具进不了沙箱(注册期显式报错,与 `_build_params_model` 缺注解同哲学);
  平台强化(prlimit / seccomp / Job Object / docker)按能力探测分层提供,单测只守
  「通用子进程 + 墙钟 + terminate」这条最低公共线,无环境不假装通过。
