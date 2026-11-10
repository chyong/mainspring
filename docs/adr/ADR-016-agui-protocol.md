# ADR-016:前端协议选型定案(AG-UI 映射层)

- 状态:已接受(2026-11-10,T11-2)
- 背景:M11 前端要实时渲染工具卡片 / diff / 审批交互,需要 server → 前端的流式
  事件协议。候选三条:① 自定义 JSON 事件协议;② WebSocket + 自研协议;③ AG-UI
  (Agent–User Interaction Protocol,CopilotKit 主导的开放协议,专为 agent 前端
  设计,原生覆盖文本流 / 工具调用 / 人工打断三类动线)。

- 决策:

  | 项 | 定案 |
  |---|---|
  | 协议 | **AG-UI**,锁定 `protocolVersion="1.0"`(2026-11 事件面) |
  | 实现形态 | **自实现映射层**,不引 ag-ui SDK:`apps/mainspring-server/mainspring_server/agui.py`,零第三方依赖 |
  | wire 格式 | JSON dict,camelCase 字段(`threadId` / `toolCallId` / `delta`),与 AG-UI 规范一致 |
  | 传输 | SSE(T11-3);AG-UI 对传输层无绑定,HTTP SSE 单向流满足前端全部消费场景 |
  | 定序 | 输入按 `(step_id, seq)` **稳定排序**(同键保输入序)后逐事件编码;协议硬约束,`encode_run` 是唯一批量入口 |

  **逐类型映射表**(RunEvent.type → AG-UI):

  | RunEvent | AG-UI | 备注 |
  |---|---|---|
  | run_started | RUN_STARTED | `protocolVersion` 随首帧下发 |
  | llm_delta(text) | TEXT_MESSAGE_START(惰性)+ CONTENT | 首个文本帧开消息,messageId 为 `msg-{n}` 确定性序号 |
  | llm_delta(tool_call) | TOOL_CALL_START(首帧带 id+name)+ ARGS | args 增量直传,拼接即全文;先到 args 先缓存,START 后补发 |
  | llm_delta(finish) | TEXT_MESSAGE_END | 文本消息收口锚点 |
  | tool_call | (补 START/ARGS)→ TOOL_CALL_END + RESULT | 回填兜底:流式没发过 START 时按 result 补齐框架;RESULT 携扩展字段 `isError`(T12-2 注记:AG-UI 1.0 无错误语义位,is_error 是内核 ToolResult 权威字段,错误卡片需要它) |
  | approval_pending / approval_resolved | CUSTOM(name=`mainspring.approval_*`) | 见下文"为什么不用 interrupt" |
  | run_finished | RUN_FINISHED | `result` = finish_reason |
  | run_failed | RUN_ERROR | `message` = message_redacted,`code` = exception_type |
  | llm_call / hook / guardrail / model_fallback / context_compact | **不映射** | 运维审计面,trace 价值在前端无消费场景 |
  | llm_delta(thinking / usage) | **不映射** | thinking 是 AG-UI Reasoning 扩展面,M10 不启用;usage 由 RUN_FINISHED 汇总 |

  1. **为什么不引 SDK**:映射面只用 AG-UI 全部事件族的 9 类,SDK 引入的是完整
     client/server 双栈与频繁迭代的依赖;核心红线(依赖最少化)优先。代价是协议
     升级靠人工对照——用逐类型快照测试锁定 wire 形状,升级 SDK/协议版本必须过
     快照,纪律与 T10-7 的 persona 快照同款。
  2. **为什么不自定义协议**:AG-UI 的文本/工具/打断三类动线与 Runner 事件面
     天然同构;自定义协议会把 M11 前端绑死在私有格式上,而 AG-UI 有现成前端
     SDK(CopilotKit 等)可直连,M12 的 Tauri 套壳也能复用。
  3. **为什么 approval 用 CUSTOM 而不是 RUN_FINISHED(interrupt)**:AG-UI 的
     interrupt 语义是「run 终止于打断,前端恢复时发起新 run」;mainspring 的
     挂起语义是「run 不终止,approve 后同一 run_id 续跑」。RUN_FINISHED 会把
     前端的"运行中"状态错误终结。CUSTOM 是协议官方扩展点,语义无损。
  4. **TOOL_CALL_ARGS 数据源硬口径**:arguments 只存在于模型流分片
     (`llm_delta(tool_call)`);`tool_call` 回填事件的 payload 不含参数,适配器
     不伪造。非流式运行(无模型流)START 照发但 ARGS 缺省,前端参数区按
     「无模型流」降级;diff 渲染的主数据源是 TOOL_CALL_RESULT.content
     (M9 payload 协议的结构化字段)。**数据源约束不是适配器偷懒**。
  5. **映射漏类型 fail-closed**:`RunEvent.type` 是 Literal 定稿,新增事件类型
     而映射未覆盖时直接抛 ValueError,不许静默吞事件——加映射 + 过快照是
     唯一出路。
  6. **mypy shim 附带决策**:mainspring(core/)的导入名是 setuptools
     package-dir 映射,PEP 660 dynamic finder 无法被 mypy 静态解析;
     `tools/mypy-shim/mainspring/` 显式重导出(strict 禁 implicit reexport,
     用 `as` 别名),`mypy_path = ["tools/mypy-shim", "."]`。shim 只供 mypy,
     运行时禁止 import;覆盖面守卫断言 shim ⊇ apps 实际 import 的子模块。

- 后果:
  - 正向:前端可直连现成 AG-UI SDK;映射层零依赖、纯函数、快照可锁;乱序注入
    安全(SSE 重连游标回放同一条路径);
  - 代价:AG-UI 协议升级需人工对照快照;thinking 流式展示留待后续(Reasoning 族);
  - 不变:core 零改动、`(step_id, seq)` 定序语义、审批挂起不终止 run 的内核行为。
