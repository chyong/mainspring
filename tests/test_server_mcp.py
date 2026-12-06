"""T15-⑧ MCP 接入装配:yaml 契约 / stdio 真跑 / 硬失败口径 / 注入与审批。

四道锁各管一件事:

1. yaml `mcp` 段契约:command / url 二选一在装载层即红,字段面冻结;
2. ``build_mcp_tools`` 真跑 ``tests/scripts/fake_mcp_server.py``(T4-1 的同一底座):
   工具带前缀注册、echo 真往返、allow 白名单过滤;
3. 失败口径:外挂缺失 / 连接失败都 SystemExit——点名要的能力不静默降级;
4. ``build_general_agent`` 注入:MCP 工具追加在编码工具集之后,独立 ApprovalHook
   默认人审(MCP 副作用不可预知,不给外挂工具开旁路)。

连接生命周期:stdio transport 持有 loop 绑定的子进程管道,测试与装配层同守
「同一事件循环内 connect → 用 → aclose」的不变量。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from mainspring.config import (
    ConfigError,
    MainspringConfig,
    McpConfig,
    McpServerConfig,
    ModelConfig,
    load_config,
)
from mainspring.model import TestModel
from mainspring.types import ToolCall
from mainspring_coding_tools import ApprovalHook, SafetyPolicy

# 装配入口注入 sandbox 引擎 / MCP 客户端:外挂缺失即整文件跳过,不再手写 --ignore 名单
pytest.importorskip("mainspring_sandbox", reason="缺 mainspring-sandbox 外挂")
pytest.importorskip("mainspring_mcp", reason="缺 mainspring-mcp 外挂")
from mainspring_server.__main__ import (
    build_general_agent,
    build_mcp_tools,
)

SCRIPT = Path(__file__).parent / "scripts" / "fake_mcp_server.py"
FAKE_TOOLS = ["echo", "add", "fail", "crash", "slow"]


def _base_config(servers: list[McpServerConfig] | None = None) -> MainspringConfig:
    return MainspringConfig(
        model=ModelConfig(provider="openai", model="test-model"),
        mcp=McpConfig(servers=servers or []),
    )


def _stdio_config(**overrides: Any) -> MainspringConfig:
    server: dict[str, Any] = {"name": "fake", "command": [sys.executable, str(SCRIPT)]}
    server.update(overrides)
    return _base_config([McpServerConfig(**server)])


# ---------------------------------------------------------------- 1. yaml 契约


def test_yaml_mcp_section_contract() -> None:
    """mcp 段逐字段落位:command / url 两种传输、timeout / allow / prefix 全可配。"""
    config = load_config(
        """
model:
  provider: openai
  model: test-model
mcp:
  servers:
    - name: fake
      command: [python, fake_mcp_server.py]
      timeout: 12.5
      allow: [echo, add]
    - name: remote
      url: http://127.0.0.1:9000/mcp
      prefix: rmt
"""
    )
    first, second = config.mcp.servers
    assert first.command == ["python", "fake_mcp_server.py"]
    assert first.timeout == 12.5
    assert first.allow == ["echo", "add"]
    assert second.url == "http://127.0.0.1:9000/mcp"
    assert second.prefix == "rmt"


@pytest.mark.parametrize(
    "server",
    [
        {"name": "n", "command": ["python", "-c", "1"], "url": "http://x/mcp"},  # 都给 = 红
        {"name": "n"},  # 都不给 = 红
    ],
)
def test_yaml_mcp_transport_is_xor(server: dict[str, Any]) -> None:
    """command 与 url 必须二选一:装载层即报 ConfigError,不拖到装配层。"""
    fields = "".join(
        f"      {key}: [{', '.join(value)}]\n"
        if isinstance(value, list)
        else f"      {key}: {value!r}\n"
        for key, value in server.items()
    )
    text = (
        "model:\n  provider: openai\n  model: test-model\n"
        "mcp:\n  servers:\n" + f"    - {fields.lstrip()}"
    )
    with pytest.raises(ConfigError):
        load_config(text)


# ---------------------------------------------------------------- 2. 真跑 stdio


async def test_no_servers_is_zero_cost() -> None:
    """servers 空 = 零开销:不建进程、不返回任何工具。"""
    clients, tools = await build_mcp_tools(_base_config())
    assert (clients, tools) == ([], [])


async def test_stdio_connect_registers_prefixed_tools_and_roundtrips() -> None:
    """真跑 fake server:工具按 `{name}__{tool}` 注册,echo 经 Tool.execute 真往返。"""
    clients, tools = await build_mcp_tools(_stdio_config())
    try:
        assert [t.spec.name for t in tools] == [f"fake__{name}" for name in FAKE_TOOLS]
        echo = tools[0]
        result = await echo.execute(
            ToolCall(id="c1", name=echo.spec.name, arguments='{"text":"你好"}')
        )
        assert not result.is_error
        assert "你好" in result.content
    finally:
        for client in clients:
            await client.aclose()


async def test_allow_filters_tools() -> None:
    """allow 白名单同时匹配原始名与注册名:只留 echo,其余不进工具表。"""
    clients, tools = await build_mcp_tools(_stdio_config(allow=["echo"]))
    try:
        assert [t.spec.name for t in tools] == ["fake__echo"]
    finally:
        for client in clients:
            await client.aclose()


async def test_custom_prefix_renames_tools() -> None:
    """prefix 显式给定时覆盖 name 缺省:注册名随 prefix 走。"""
    clients, tools = await build_mcp_tools(_stdio_config(prefix="fs"))
    try:
        assert [t.spec.name for t in tools] == [f"fs__{name}" for name in FAKE_TOOLS]
    finally:
        for client in clients:
            await client.aclose()


# ---------------------------------------------------------------- 3. 失败口径


async def test_missing_plugin_hard_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """配了 servers 而外挂缺失 = SystemExit,不静默降级(与 --memory-db 同口径)。"""
    monkeypatch.setitem(sys.modules, "mainspring_mcp", None)
    with pytest.raises(SystemExit, match="mainspring-mcp"):
        await build_mcp_tools(_stdio_config())


async def test_unreachable_server_hard_fails() -> None:
    """连接失败(可执行文件不存在)= 装配即红,不带着残缺工具表面世。"""
    config = _stdio_config(command=["definitely-not-a-real-exe-xyz"])
    with pytest.raises(SystemExit, match="连接失败"):
        await build_mcp_tools(config)


# ---------------------------------------------------------------- 4. 装配注入


async def test_general_agent_appends_mcp_tools_with_approval(tmp_path: Path) -> None:
    """MCP 工具追加在编码工具集之后,且独立 ApprovalHook 默认人审。"""
    clients, tools = await build_mcp_tools(_stdio_config())
    try:
        agent, _ = build_general_agent(
            _base_config(),
            policy=SafetyPolicy(tmp_path),
            model=TestModel(["好的"]),
            extra_tools=tools,
        )
        names = [t.spec.name for t in agent.tools]
        assert names[-len(tools) :] == [t.spec.name for t in tools]  # 追加在尾部
        assert "read_file" in names  # 编码工具集仍在
        approvals = [
            hook
            for hook in agent.hooks
            if isinstance(hook, ApprovalHook) and "fake__echo" in hook.names
        ]
        assert len(approvals) == 1, "MCP 工具必须有独立审批 Hook(默认人审)"
    finally:
        for client in clients:
            await client.aclose()
