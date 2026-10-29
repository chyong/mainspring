"""mainspring-mcp:MCP client 外挂(实现由 T4-1 落地,L 级硬骨头)。

装了就把 MCP 工具注册进 core 的 ToolRegistry,core 对 MCP 零感知(ADR-011)。
规划:stdio + streamable HTTP 双 transport;工具名前缀消歧;
schema → ToolSpec 转换器;连接生命周期与 session 的关系先写设计小节再动手;
server 崩溃 → 工具返回 is_error,run 不炸。
"""
