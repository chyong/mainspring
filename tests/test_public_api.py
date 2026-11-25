"""T0-3:公开 API 预算守卫——双层口径(2026-10-30 接口复审定稿,替代原「总数 ≤ 20」单层)。

单层口径作废原因:核心类型 ~28 + 辅助类型 5 + 异常 ≥6,总数 ≥40,「总数 ≤ 20」算术不成立
(骨架期为空、快照 trivially 绿,冲突被掩盖)。

双层预算:
- 第一层(模块层):core/ 每个顶层模块必须显式定义 __all__ 并进 EXPECTED_MODULE_ALL 快照;
  总量不限,新增符号必须显式改快照,review 可见;
- 第二层(顶层重导出层):core/__init__.py 的 __all__ ≤ 20 个精选符号并进 EXPECTED_TOP_LEVEL
  快照;子模块符号经顶层签名合法引用(Runner.run 引 Session、TracingSink.emit 引 RunEvent 等),
  不占顶层预算。

顶层 20 符号定稿清单(2026-10-30 三轮复审;T7-1 正名 SkillSource → SystemFragmentSource,
T1-x 落地对应符号时逐个填入 EXPECTED_TOP_LEVEL):
    Agent / Runner / RunConfig / RunContext / RunResult / Message / Part / TextPart /
    ImagePart / Usage / ToolCall / ToolResult / tool(装饰器) / ModelSettings /
    HookVerdict / ChatModel / SessionStore / TracingSink / SystemFragmentSource /
    StaticSkill
    (TestModel、ToolSpec、Provider、ModelProfile、RunEvent、ContextPolicy、ConsoleSink、
     MemoryStore 与异常类退子模块重导出,不占顶层预算)
"""

import importlib
import pkgutil
import types as _builtin_types

import mainspring

# ---- 第一层快照:模块 __all__(骨架期全空,各卡落地时填入并保持一致) ----
EXPECTED_MODULE_ALL: dict[str, list[str]] = {
    # T1-1 词汇表
    "types": [
        "DepsT",
        "TextPart",
        "ImagePart",
        "Part",
        "ToolSpec",
        "ToolCall",
        "ToolResult",
        "Message",
        "Usage",
        "ModelFinishReason",
        "ModelResponse",
        "RunEventType",
        "RunFinishReason",
        "RunEvent",
        "HookVerdict",
        "PendingCall",
        "RunConfig",
        "RunSnapshot",
        "RunContext",
        "RUN_FINISH_REASON_BY_MODEL",
        "model_to_run_finish_reason",
        "RunResult",
    ],
    # T1-2 异常层级单点收口
    "errors": [
        "MainspringError",
        "ModelAPIError",
        "AgentRunError",
        "ToolRetryError",
        "SessionBusy",
        "UnsupportedCapability",
        "ConfigError",
        "RETRYABLE_ERROR_TYPES",
        # T2-9 错误分类表(可重试 / 可降级两列,provider 与上层共用一份)
        "DEGRADABLE_ERROR_TYPES",
        "ERROR_CLASSIFICATION",
        "ErrorClass",
    ],
    # T1-2 模型层(Provider / ModelProfile 六轮终审前移至本模块)
    "model": [
        "RetryPolicy",
        "ModelSettings",
        "ModelProfile",
        "Provider",
        "ToolCallDelta",
        "StreamEvent",
        "ChatModel",
        "ConcurrencyLimitedModel",
        "FallbackEvent",
        "FallbackModel",
        "StreamAggregator",
        "TestModel",
        "ModelCall",
        "call_with_retry",
        "drain_fallbacks",
        "stream_single_retry",
    ],
    # T1-5 工具系统
    "tool": [
        "TOOL_RESULT_CLOSE",
        "TOOL_RESULT_OPEN",
        "Tool",
        "ToolRegistry",
        "clean_schema_for_strict",
        "tool",
    ],
    "agent": [
        "Agent",
        "SystemFragmentSource",
        "StaticSkill",
    ],
    "runner": [
        "RunConfig",
        "RunResult",
        "Runner",
    ],
    # T1-7 会话与追踪
    "session": [
        "MemoryCheckpoint",
        "MemoryStore",
        "RunCheckpoint",
        "Session",
        "SessionStore",
    ],
    # T2-5 token 计数
    "tokens": [
        "CharEstimateCounter",
        "TiktokenCounter",
        "TokenCounter",
        "count_cjk",
        "default_counter",
    ],
    # T3-7 上下文压缩
    "context": [
        "CompactResult",
        "ContextManager",
        "ContextPolicy",
        "extractive_summary",
    ],
    # T2-3 护栏(与 hook 事件分流,§2.4)
    "guardrails": [
        "Guardrail",
        "InputGuardrail",
        "OutputGuardrail",
        "GuardrailOutcome",
        "GuardrailPipeline",
        "GuardrailViolation",
        "PromptInjectionGuardrail",
    ],
    # T3-4 结构化输出三策略(策略选择由 Profile 驱动)
    "output": [
        "STRUCTURED_TOOL_NAME",
        "OutputRetry",
        "OutputStrategy",
        "OutputValidationError",
        "StructuredOutputModel",
        "drain_output_retries",
        "output_prompt",
        "output_tools",
        "parse_output",
        "response_format_for",
        "select_strategy",
    ],
    "hooks": [
        "Hook",
        "HookAudit",
        "HookDecision",
        "HookPipeline",
        "PermissionHook",
        "build_pipeline",
    ],
    "tracing": [
        "ConsoleSink",
        "TracingSink",
        "redact_event",
        "redact_payload",
    ],
    # T21 运维日志(事件 → logging 桥接;不进顶层预算)
    "logconf": [
        "configure_logging",
        "log_event",
        "run_prefix",
    ],
    # T2-8 录制回放 + CI 禁网(测试替身,不占顶层预算)
    "testing": [
        "NetworkBlocked",
        "RecordedInteraction",
        "RecordingFixture",
        "RecordingModel",
        "ReplayModel",
        "RequestDigest",
        "block_network",
        "fixture_path",
        "load_fixture",
        "new_fixture",
        "request_digest",
        "save_fixture",
    ],
    "providers": [
        "PROVIDER_SPECS",
        "ProviderSpec",
        "apply_profile",
        "build_provider",
        "default_profile",
        "lazy_import",
    ],
    # T1-11 配置装载与装配
    "config": [
        "AgentConfig",
        "LangfuseConfig",
        "MainspringConfig",
        "McpConfig",
        "McpServerConfig",
        "ModelConfig",
        "ModelSettingsConfig",
        "RetryPolicyConfig",
        "RunSection",
        "SessionBackend",
        "SessionConfig",
        "TracingConfig",
        "WebSection",
        "build_agent",
        "build_model",
        "build_run_config",
        "build_runner",
        "build_sink",
        "build_store",
        "load_config",
        "load_config_file",
        "parse_duration",
    ],
}

# ---- 第二层快照:顶层重导出(20 符号定稿清单见 docstring,T1-x 落地时逐个填入) ----
EXPECTED_TOP_LEVEL: list[str] = [
    "Message",
    "Part",
    "TextPart",
    "ImagePart",
    "Usage",
    "ToolCall",
    "ToolResult",
    "RunConfig",
    "RunContext",
    "RunResult",
    "Runner",
    "HookVerdict",
    "ModelSettings",
    "ChatModel",
    "SessionStore",
    "TracingSink",
    "SystemFragmentSource",
    "StaticSkill",
    "Agent",
    "tool",
]


def _actual_top_level_modules() -> set[str]:
    return {m.name for m in pkgutil.iter_modules(mainspring.__path__)}


def test_module_all_registered_and_snapshot() -> None:
    # 完整性:core 下新增顶层模块必须显式登记进 EXPECTED_MODULE_ALL,漏登记即红
    actual = _actual_top_level_modules()
    missing = sorted(set(EXPECTED_MODULE_ALL) - actual)
    assert missing == [], f"EXPECTED_MODULE_ALL 中的模块在 core/ 下不存在:{missing}"
    unregistered = sorted(actual - set(EXPECTED_MODULE_ALL))
    assert unregistered == [], f"core/ 新增顶层模块未登记进 EXPECTED_MODULE_ALL:{unregistered}"
    # 快照一致:每模块显式 __all__ 且与快照逐项一致
    for name, expected in EXPECTED_MODULE_ALL.items():
        module = importlib.import_module(f"mainspring.{name}")
        declared = getattr(module, "__all__", None)
        assert declared is not None, f"mainspring.{name} 未定义 __all__(第一层要求每模块显式声明)"
        assert sorted(declared) == sorted(expected), (
            f"mainspring.{name}.__all__ 快照不一致:请同步 EXPECTED_MODULE_ALL "
            f"并在 review 中说明新增理由"
        )


def test_top_level_budget() -> None:
    """第二层预算:顶层重导出 ≤ 20 个精选符号。

    预算本身就是不变量——顶层命名空间必须一眼能读完;超限的唯一合法出路是
    新符号退子模块重导出,而不是放宽预算。
    """
    assert len(mainspring.__all__) <= 20, (
        f"顶层重导出预算超限:{len(mainspring.__all__)} > 20;"
        f"子模块符号退子模块重导出(如 mainspring.testing.TestModel),不占顶层预算"
    )


def test_top_level_snapshot() -> None:
    """顶层清单被 EXPECTED_TOP_LEVEL 逐项冻结:增删任何重导出都必须改快照并留 review 痕迹。

    快照把「顺手加个重导出」变成显式决策,防止公开面在无人察觉时扩张。
    """
    assert sorted(mainspring.__all__) == sorted(EXPECTED_TOP_LEVEL), (
        "顶层重导出快照不一致:请同步 EXPECTED_TOP_LEVEL(20 符号定稿清单见本模块 docstring)"
    )


def test_no_undeclared_public_names() -> None:
    # 豁免规则:子模块被 import 后会成为包属性,属合法运行时表面,不算未声明符号;
    # 本用例抓的是「裸函数/裸类漏进顶层」这种真正的公开面泄漏
    undeclared = [
        name
        for name in dir(mainspring)
        if not name.startswith("_")
        and name not in mainspring.__all__
        and not isinstance(getattr(mainspring, name), _builtin_types.ModuleType)
    ]
    assert undeclared == [], f"未列入顶层 __all__ 的非模块公开符号:{undeclared}"
