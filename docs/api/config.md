# mainspring.config

yaml 配置装载与 Agent / Runner 装配

> 本页由 `scripts/gen_api_docs.py` 从模块 `__all__` 自动生成,请勿手改。
> 新增或删除公开符号:先改模块 `__all__` 与 `tests/test_public_api.py` 快照,
> 再重新生成本页。

::: mainspring.config
    options:
      members:
        - AgentConfig
        - LangfuseConfig
        - MainspringConfig
        - McpConfig
        - McpServerConfig
        - ModelConfig
        - ModelSettingsConfig
        - RetryPolicyConfig
        - RunSection
        - SessionBackend
        - SessionConfig
        - TracingConfig
        - WebSection
        - build_agent
        - build_model
        - build_run_config
        - build_runner
        - build_sink
        - build_store
        - load_config
        - load_config_file
        - parse_duration
