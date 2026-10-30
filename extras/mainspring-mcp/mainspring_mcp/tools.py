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
    """MCP tools/list 的一项 → core ToolSpec(名称加前缀,schema 只清洗不重建)。"""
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
    """`{prefix}__{raw_name}` + provider 安全字符清洗 + 超长截断(带哈希)。"""
    safe_prefix = _NAME_PATTERN.sub("_", prefix) or "mcp"
    safe_name = _NAME_PATTERN.sub("_", raw_name) or "tool"
    combined = f"{safe_prefix}__{safe_name}"
    if len(combined) <= _MAX_NAME_LENGTH:
        return combined
    digest = sha1(combined.encode("utf-8")).hexdigest()[:8]
    head = combined[: _MAX_NAME_LENGTH - 9]
    return f"{head}_{digest}"


def _clean_schema(raw: Any) -> dict[str, Any]:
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
    """把一个 MCP client 的工具注册进 core ToolRegistry(前缀 + 过滤 + 超时)。"""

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
    """MCP tools/call 结果 → 模型可读文本(content + structuredContent)。"""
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
