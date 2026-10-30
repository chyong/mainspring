"""追踪:TracingSink Protocol + ConsoleSink。

规划内容:

    T1-7  TracingSink Protocol(emit(RunEvent))最小实现 ConsoleSink,
          输出覆盖 RunEvent 全部 type 枚举(run/llm/tool/guardrail/approval/finished 等);
          事件 redaction 钩子:密钥与敏感字段进事件/序列化前脱敏
          (与 T1-3 api_key 只经环境变量的约定联动)
    T4-4  OTel 导出为外挂(extras/mainspring-otel),core 不依赖
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
