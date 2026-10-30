# mainspring.model

ChatModel 抽象、模型设置、Provider 注册与包装器(降级 / 限流 / 测试替身)

> 本页由 `scripts/gen_api_docs.py` 从模块 `__all__` 自动生成,请勿手改。
> 新增或删除公开符号:先改模块 `__all__` 与 `tests/test_public_api.py` 快照,
> 再重新生成本页。

::: mainspring.model
    options:
      members:
        - ChatModel
        - ConcurrencyLimitedModel
        - FallbackEvent
        - FallbackModel
        - ModelCall
        - ModelProfile
        - ModelSettings
        - Provider
        - RetryPolicy
        - StreamAggregator
        - StreamEvent
        - TestModel
        - ToolCallDelta
        - call_with_retry
        - drain_fallbacks
        - stream_single_retry
