# ADR-012:组合优于继承 + 专用异常层级

- 状态:已接受(2026-10-29)
- 背景:模型层增强能力(容灾 / 限流 / 录制)若走继承会组合爆炸;错误处理若靠解析报错字符串则脆弱。
- 决策:FallbackModel / ConcurrencyLimitedModel / RecordingModel 全部是 ChatModel 包装器,可任意叠加;定义专用异常层级 ModelAPIError(可重试)/ AgentRunError / ToolRetryError / MaxTurnsExceeded,调用方靠异常类型区分「重试能否救」。
- 后果:能力正交组合,继承链为空;错误处理结构化,永不解析报错字符串。
