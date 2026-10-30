"""模型层:ChatModel 抽象 + ModelSettings + 包装器族。

规划内容:

    T1-2  ChatModel 抽象(chat / stream 双入口 + profile / provider 挂载)、
          ModelSettings 字段表(§2.3)、RetryPolicy、Provider + ModelProfile
          (六轮终审:自 T1-3 providers/base.py 前移——ChatModel 字段引用在先)、
          异常层级(core/errors.py 单点收口:ModelAPIError / AgentRunError / ToolRetryError
          / SessionBusy / UnsupportedCapability;MaxTurnsExceeded 已于五轮复审除名,ADR-012)、
          最小 TestModel
    T2-8  TestModel 完善 + RecordingModel 录制回放
    T2-9  RetryPolicy 落地 + ConcurrencyLimitedModel 包装器
    T3-3  FallbackModel 组合器(ADR-003:首字节前失败可降级,流中途失败向上抛)
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
