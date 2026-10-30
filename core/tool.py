"""工具系统:@tool / ToolRegistry / 执行管道(工具三件套 ToolSpec/ToolCall/ToolResult 归 types.py,
六轮终审)。

规划内容(T1-5 落地,形状见 §2.7):

    @tool 装饰器:类型注解自动生成 JSON Schema,签名即 schema
    ToolRegistry:四类工具源收编,同名注册冲突显式报错
    执行管道:校验 → 执行 → 回填;Pydantic 校验失败产出「教模型自愈」错误(含参数名与定位)
    ToolSpec.timeout 生效(默认 60s),超时转 is_error,不拖死整个 run
    def 工具自动 asyncio.to_thread 包装,同步工具不阻塞事件循环
    工具输出统一分隔标记包裹(防注入第一道防线);不可信来源带 untrusted 标记
    工具重试语义:默认不自动重试副作用工具;声明幂等键才允许 ToolRetryError
"""

# T0-3 第一层:公开符号显式声明(快照见 tests/test_public_api.py;骨架期为空,各卡落地时填入)
__all__: list[str] = []
