"""schema → ToolSpec 转换与注册:core 对 MCP 零感知的唯一接线点。

原则(T4-1):

1. **MCP 的 inputSchema 就是唯一事实源**:不再二次生成 schema,只做清洗(补齐
   `type: object`、剔除不存在的 required、去掉 `$schema` 键);
2. **参数模型宽松接收**:MCP 允许复杂 schema(oneOf / 嵌套对象),按 JSON Schema
   重建 pydantic 模型容易把合法调用判错;这里用 `extra="allow"` 的透传模型,
   校验交给 MCP server(它才是 schema 的权威);
3. **工具名前缀消歧**:`{prefix}__{mcp_tool_name}`,provider 侧再做字符清洗与 64 字符
   截断(加短哈希),不同 server 的同名工具不再碰撞;
4. **结果统一收口**:content 数组拼成文本,`isError=true` 抛 `MCPToolCallError`,
   由 core 的 Tool 执行管道转 is_error 回填——server 崩溃不炸 run。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from hashlib import sha1
from typing import Any

from mainspring.tool import Tool, ToolRegistry
from mainspring.types import ToolSpec
from pydantic import BaseModel, ConfigDict

from .client import MCPClient, MCPError, MCPToolCallError

__all__ = [
    "MCPToolBridge",
    "format_tool_result",
    "register_mcp_tools",
    "tool_spec_from_mcp",
]

_NAME_PATTERN = re.compile(r"[^A-Za-z0-9_-]")
_MAX_NAME_LENGTH = 64


class _AnyArguments(BaseModel):
    """透传参数模型:`extra="allow"` 保留全部入参,不做二次校验。"""

    model_config = ConfigDict(extra="allow")


def tool_spec_from_mcp(
    tool: Mapping[str, Any],
    *,
    prefix: str = "mcp",
    timeout: float = 60.0,
) -> ToolSpec:
    """MCP tools/list 的一项 → core ToolSpec(名称加前缀,schema 只清洗不重建)。

    description 缺失或为空时回退用原始工具名;timeout 原样写入 spec,由 core 的工具
    执行管道统一执行;name 缺失 / 非字符串 / 空串抛 MCPError。
    """
    raw_name = tool.get("name")
    if not isinstance(raw_name, str) or not raw_name:
        raise MCPError(f"MCP 工具缺少合法 name:{tool!r}")
    name = prefixed_name(prefix, raw_name)
    description = tool.get("description")
    schema = _clean_schema(tool.get("inputSchema"))
    return ToolSpec(
        name=name,
        description=description if isinstance(description, str) and description else raw_name,
        parameters=schema,
        timeout=timeout,
    )


def prefixed_name(prefix: str, raw_name: str) -> str:
    """`{prefix}__{raw_name}` + provider 安全字符清洗 + 超长截断(带哈希)。

    必须是纯函数:同一输入永远得到同一注册名,多轮对话里的重复调用才能命中同一工具。
    超长名保留前 55 字符 + 8 位 sha1 短哈希,不同超长名之间也不会互相顶替。
    """
    safe_prefix = _NAME_PATTERN.sub("_", prefix) or "mcp"
    safe_name = _NAME_PATTERN.sub("_", raw_name) or "tool"
    combined = f"{safe_prefix}__{safe_name}"
    if len(combined) <= _MAX_NAME_LENGTH:
        return combined
    digest = sha1(combined.encode("utf-8")).hexdigest()[:8]
    head = combined[: _MAX_NAME_LENGTH - 9]
    return f"{head}_{digest}"


def _clean_schema(raw: Any) -> dict[str, Any]:
    """schema 清洗三步:去掉 `$schema` 键、补齐 `type: object`、剔除指向不存在属性的
    required 项。输入不是 dict(缺 schema / 类型不对)时返回空 object 兜底——参数校验
    的权威在 MCP server 侧(见模块 docstring 第 2 条)。
    """
    if not isinstance(raw, dict):
        return {"type": "object", "properties": {}}
    schema = {key: value for key, value in raw.items() if key != "$schema"}
    schema.setdefault("type", "object")
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        properties = {}
        schema["properties"] = properties
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = [item for item in required if item in properties]
    elif "required" in schema:
        schema.pop("required")
    return schema


class MCPToolBridge:
    """把一个 MCP client 的工具注册进 core ToolRegistry(前缀 + 过滤 + 超时)。

    prefix 缺省取 client.name(不同 server 用不同 client 名自然消歧);timeout 缺省
    继承 client.timeout;allow 同时匹配 MCP 原始工具名与加前缀后的注册名,任一命中即保留。
    """

    def __init__(
        self,
        client: MCPClient,
        *,
        prefix: str | None = None,
        timeout: float | None = None,
        allow: Sequence[str] | None = None,
    ) -> None:
        self.client = client
        self.prefix = prefix if prefix is not None else client.name
        self.timeout = timeout if timeout is not None else client.timeout
        self.allow = tuple(allow) if allow is not None else None

    async def tools(self) -> list[Tool]:
        """拉取 MCP 工具列表并构造成 core Tool(尚未注册)。"""
        listed = await self.client.list_tools()
        tools: list[Tool] = []
        for item in listed:
            spec = tool_spec_from_mcp(item, prefix=self.prefix, timeout=self.timeout)
            raw_name = str(item.get("name", ""))
            if (
                self.allow is not None
                and raw_name not in self.allow
                and spec.name not in self.allow
            ):
                continue
            tools.append(self._build_tool(spec, raw_name))
        return tools

    def _build_tool(self, spec: ToolSpec, raw_name: str) -> Tool:
        """构造 Tool:闭包捕获 client 与 MCP 原始工具名——注册名带前缀,server 只认原始名。

        isError=true 在 invoke 里转 MCPToolCallError,再由 core 的工具执行管道转
        is_error 回填——server 崩溃不炸 run(模块 docstring 第 4 条)。
        """
        client = self.client

        async def invoke(**arguments: Any) -> str:
            result = await client.call_tool(raw_name, arguments)
            text = format_tool_result(result)
            if bool(result.get("isError")):
                raise MCPToolCallError(text)
            return text

        return Tool(spec=spec, func=invoke, params_model=_AnyArguments)

    async def register(self, registry: ToolRegistry) -> list[Tool]:
        """注册进 ToolRegistry 并返回成功注册的 Tool 列表。"""
        tools = await self.tools()
        for instance in tools:
            registry.register(instance)
        return tools


async def register_mcp_tools(
    registry: ToolRegistry,
    client: MCPClient,
    *,
    prefix: str | None = None,
    timeout: float | None = None,
    allow: Sequence[str] | None = None,
) -> list[Tool]:
    """便捷函数:`register_mcp_tools(registry, client)` 一行完成接入。"""
    return await MCPToolBridge(client, prefix=prefix, timeout=timeout, allow=allow).register(
        registry
    )


def format_tool_result(result: Mapping[str, Any]) -> str:
    """MCP tools/call 结果 → 模型可读文本(content + structuredContent)。

    content 数组逐项转文本:text 原样;image / audio / resource_link 降级为占位说明
    (v1 不解析二进制);resource 取内嵌文本或 JSON 序列化。structuredContent 非空时
    以 JSON 追加在文本后;整体为空返回占位串,工具结果永不为空。
    """
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            parts.append(_format_content_item(item))
    structured = result.get("structuredContent")
    if structured not in (None, {}, []):
        parts.append(json.dumps(structured, ensure_ascii=False, default=str))
    text = "\n".join(part for part in parts if part)
    return text or "(MCP 工具返回空结果)"


def _format_content_item(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item)
    kind = item.get("type")
    if kind == "text":
        value = item.get("text")
        return value if isinstance(value, str) else ""
    if kind == "image":
        mime = item.get("mimeType", "unknown")
        return f"[图像内容:{mime}(v1 不解析二进制)]"
    if kind == "audio":
        return "[音频内容:v1 不支持]"
    if kind == "resource":
        resource = item.get("resource")
        if isinstance(resource, dict) and "text" in resource:
            return str(resource["text"])
        return json.dumps(resource, ensure_ascii=False, default=str)
    if kind == "resource_link":
        return f"[资源链接:{item.get('uri', '')}]"
    return json.dumps(item, ensure_ascii=False, default=str)
