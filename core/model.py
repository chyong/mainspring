"""模型层:ChatModel 抽象 + ModelSettings + 包装器族。

规划内容:

    T1-2  ChatModel 抽象(chat / stream 双入口 + profile / provider 挂载)、
          ModelSettings 字段表(§2.3)、RetryPolicy、异常层级
          (ModelAPIError / AgentRunError / MaxTurnsExceeded 等,ADR-012)、最小 TestModel
    T1-3  Provider 与 ModelProfile(能力标志驱动降级,§2.8)
    T2-8  TestModel 完善 + RecordingModel 录制回放
    T2-9  RetryPolicy 落地 + ConcurrencyLimitedModel 包装器
    T3-3  FallbackModel 组合器(ADR-003:首字节前失败可降级,流中途失败向上抛)
"""
