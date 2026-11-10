"""T10-2 只读工具组:真实仓库可用性 / strict schema / 错误路径 / UTF-8 / payload 快照。

全部零 API key:工具经 core 的 ToolRegistry 执行,不碰模型,不需要网络。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mainspring.tool import (
    TOOL_RESULT_CLOSE,
    TOOL_RESULT_OPEN,
    ToolRegistry,
    clean_schema_for_strict,
)
from mainspring.types import ToolCall, ToolResult
from mainspring_coding_tools import SafetyPolicy, build_read_tools

REPO_ROOT = Path(__file__).resolve().parents[1]
SNAPSHOTS = Path(__file__).parent / "fixtures" / "coding_tools"


def _registry(root: Path | SafetyPolicy) -> ToolRegistry:
    registry = ToolRegistry()
    for instance in build_read_tools(root):
        registry.register(instance)
    return registry


async def _call(registry: ToolRegistry, name: str, **args: Any) -> ToolResult:
    return await registry.execute(
        ToolCall(id="c1", name=name, arguments=json.dumps(args, ensure_ascii=False))
    )


def _payload(result: ToolResult) -> dict[str, Any]:
    """剥掉 <tool_result> 包裹,还原工具返回的结构化 dict。"""
    assert not result.is_error, f"工具意外报错:{result.content}"
    text = result.content.removeprefix(TOOL_RESULT_OPEN).removesuffix(TOOL_RESULT_CLOSE).strip()
    return json.loads(text)


def _assert_strict_node(node: Any) -> None:
    """OpenAI strict:每个对象节点 additionalProperties=False 且全部属性 required。"""
    if isinstance(node, list):
        for item in node:
            _assert_strict_node(item)
        return
    if not isinstance(node, dict):
        return
    properties = node.get("properties")
    if isinstance(properties, dict):
        assert node["additionalProperties"] is False
        assert node["required"] == list(properties)
    for value in node.values():
        _assert_strict_node(value)


def _mini_repo(root: Path) -> None:
    """构造稳定小仓库:中文路径 + 中文内容 + 固定 mtime(glob 排序可快照)。"""
    (root / "src").mkdir()
    (root / "docs").mkdir()
    (root / "src" / "中文.py").write_text("发条供力\n擒纵控速\n", encoding="utf-8")
    (root / "src" / "util.py").write_text("class Runner:\n    pass\n", encoding="utf-8")
    (root / "docs" / "readme.md").write_text("发条\n", encoding="utf-8")
    for index, path in enumerate(sorted(root.rglob("*"))):
        if path.is_file():
            os.utime(path, (1_000_000_000 + index, 1_000_000_000 + index))


def _snapshot(name: str, payload: dict[str, Any]) -> None:
    """payload 与黄金快照逐字比对(形状冻结,T12-2 前端按此消费)。"""
    golden = json.loads((SNAPSHOTS / name).read_text(encoding="utf-8"))
    assert payload == golden, f"{name} payload 形状漂移:前端 diff/卡片须联动评审"


async def test_read_tools_work_on_this_repository() -> None:
    """三工具在本仓库真实可用(不是只在 tmp 玩具目录里跑通)。"""
    registry = _registry(REPO_ROOT)

    read = _payload(
        await _call(registry, "read_file", path="core/tool.py", start_line=49, end_line=50)
    )
    assert read["path"] == "core/tool.py"
    assert read["lines"][1]["text"].startswith("TOOL_RESULT_OPEN")
    assert read["text"].startswith("49→")

    found = _payload(await _call(registry, "glob", pattern="core/*.py", limit=100))
    assert found["count"] >= 15
    assert "core/tool.py" in [entry["path"] for entry in found["matches"]]
    assert all(entry["path"].startswith("core/") for entry in found["matches"])

    hit = _payload(
        await _call(
            registry,
            "grep",
            pattern="class ToolRegistry",
            path="core",
            file_glob="*.py",
            mode="content",
        )
    )
    assert hit["matches"] == [{"path": "core/tool.py", "line": 135, "text": "class ToolRegistry:"}]


def test_schemas_pass_strict_cleaning() -> None:
    """三工具参数 schema 过 clean_schema_for_strict 校验(对象节点全 required)。"""
    for instance in build_read_tools(REPO_ROOT):
        cleaned = clean_schema_for_strict(instance.spec.parameters)
        _assert_strict_node(cleaned)
        assert "properties" in cleaned


async def test_error_paths_become_is_error_results() -> None:
    """文件不存在 / 非法正则 / 根外路径都不炸 run,回填可自愈的 is_error。"""
    registry = _registry(REPO_ROOT)
    cases = [
        ("read_file", {"path": "no-such-file.py"}, "文件不存在"),
        ("grep", {"pattern": "["}, "非法正则"),
        ("read_file", {"path": "../outside.py"}, "越出项目根"),
        ("read_file", {"path": str(REPO_ROOT / "core" / "tool.py")}, "拒绝绝对路径"),
        ("glob", {"pattern": "../core/*.py"}, "越界的 glob"),
    ]
    for name, args, marker in cases:
        result = await _call(registry, name, **args)
        assert result.is_error, f"{name} {args} 应回填错误"
        assert marker in result.content, f"{name} 错误原因应含 {marker}"


async def test_utf8_and_chinese_paths_on_windows(tmp_path: Path) -> None:
    """全链路 UTF-8 显式声明:中文目录 + 中文内容,读 / glob / grep 三处一致。"""
    _mini_repo(tmp_path)
    registry = _registry(tmp_path)

    read = _payload(await _call(registry, "read_file", path="src/中文.py"))
    assert [entry["text"] for entry in read["lines"]] == ["发条供力", "擒纵控速"]
    assert read["encoding"] == "utf-8"

    found = _payload(await _call(registry, "glob", pattern="**/*.py"))
    assert {entry["path"] for entry in found["matches"]} == {"src/中文.py", "src/util.py"}

    hit = _payload(await _call(registry, "grep", pattern="发条", file_glob="*.py", mode="content"))
    assert hit["matches"] == [{"path": "src/中文.py", "line": 1, "text": "发条供力"}]


async def test_truncation_flags_are_explicit() -> None:
    """任何超限都必须带 truncated=True,不许静默丢数据。"""
    registry = _registry(REPO_ROOT)
    read = _payload(await _call(registry, "read_file", path="core/tool.py", max_lines=3))
    assert read["truncated"] is True and len(read["lines"]) == 3
    found = _payload(await _call(registry, "glob", pattern="core/*.py", limit=2))
    assert found["truncated"] is True and len(found["matches"]) == 2
    hit = _payload(
        await _call(registry, "grep", pattern="def ", path="core", file_glob="*.py", max_matches=2)
    )
    assert hit["truncated"] is True and len(hit["matches"]) == 2


async def test_payload_snapshots(tmp_path: Path) -> None:
    """五个 payload 形状锁进黄金快照:read / glob / grep 三模式。"""
    _mini_repo(tmp_path)
    registry = _registry(tmp_path)
    _snapshot("read_file.json", _payload(await _call(registry, "read_file", path="src/中文.py")))
    _snapshot("glob.json", _payload(await _call(registry, "glob", pattern="**/*.py", limit=2)))
    _snapshot(
        "grep_content.json",
        _payload(await _call(registry, "grep", pattern="发条", file_glob="*.py", mode="content")),
    )
    for mode in ("files_with_matches", "count"):
        _snapshot(
            f"grep_{mode}.json",
            _payload(
                await _call(
                    registry,
                    "grep",
                    pattern="发条|Runner",
                    file_glob="*.py",
                    mode=mode,
                )
            ),
        )
