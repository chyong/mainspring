"""T5-1 API 参考生成器:文档里的符号清单只能来自代码本身。

两级来源,不留第二份事实:
- 模块清单:``mainspring`` 包下实际存在的顶层模块(pkgutil 发现);
- 符号清单:各模块的 ``__all__``(第一层公开 API 预算,见 tests/test_public_api.py)。

因此「库里新增/删掉一个公开符号」必然改动本脚本的输出;tests/test_docs.py 重新生成
并与仓库内 docs/api 逐字比对,漂移即红。与 T0-3 的 __all__ 快照构成两道闸:
快照管「符号该不该公开」,本脚本管「公开的有没有被文档写出来」。

用法:
    uv run --no-sync python scripts/gen_api_docs.py            # 写入 docs/api/
    uv run --no-sync python scripts/gen_api_docs.py --check    # 只校验,不落盘
"""

from __future__ import annotations

import argparse
import importlib
import pkgutil
import sys
from pathlib import Path

import mainspring

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / "docs" / "api"

# 每页顶部的一句话说明:只用于导航与总览,不影响符号清单。
# 漏登记不报错,只在索引和页首留下空白摘要——新增顶层模块时三处同步:
# __all__ 快照(tests/test_public_api.py)→ 这张表 → 重新生成文档
MODULE_SUMMARY: dict[str, str] = {
    "types": "统一词汇表:Message / Usage / RunEvent / 工具三件套 / 检查点与运行配置",
    "errors": "异常层级与错误分类表(可重试 / 可降级)",
    "model": "ChatModel 抽象、模型设置、Provider 注册与包装器(降级 / 限流 / 测试替身)",
    "tool": "@tool 装饰器、工具注册表与统一执行管道",
    "agent": "Agent 声明面与 SystemFragmentSource 装配点",
    "runner": "Runner 执行循环、终止条件与 HITL 恢复入口",
    "session": "会话存储 Protocol、内存后端与 RunCheckpoint",
    "tokens": "token 计数器(字符估算 / tiktoken)",
    "context": "上下文压缩策略与实现",
    "guardrails": "输入 / 输出护栏与并行 fail-fast 管道",
    "output": "结构化输出三策略(原生 json_schema / prompt 校验 / 工具折叠)",
    "hooks": "Hook Protocol、裁决与最小权限白名单",
    "tracing": "TracingSink、ConsoleSink 与事件脱敏",
    "logconf": "运维日志:RunEvent → logging 桥接、命名空间配置与关联前缀(T21)",
    "testing": "测试替身:录制回放、请求摘要与 CI 禁网",
    "providers": "provider 方言注册表与装配入口",
    "config": "yaml 配置装载与 Agent / Runner 装配",
}


def top_level_modules() -> list[str]:
    """按名字排序的 core 顶层模块清单(不含 ``__init__`` 与子包内部模块)。"""
    return sorted(module.name for module in pkgutil.iter_modules(mainspring.__path__))


def module_all(module_name: str) -> list[str]:
    """取模块 ``__all__`` 并在缺失时显式失败——文档不允许「猜」公开面。"""
    module = importlib.import_module(f"mainspring.{module_name}")
    names = getattr(module, "__all__", None)
    if not names:
        raise RuntimeError(f"mainspring.{module_name} 未声明 __all__,无法生成 API 参考")
    return list(names)


def render_module_page(module_name: str, names: list[str]) -> str:
    """渲染单个模块页:mkdocstrings 的 ``:::`` 指令 + members 逐符号清单。

    输出正文被 tests/test_docs.py 与 docs/api 逐字比对,所以页面结构只能在这里改;
    _diff(校验)与 generate(写盘)复用本函数,两条口径才不会各说各话。
    """
    summary = MODULE_SUMMARY.get(module_name, "")
    lines = [
        f"# mainspring.{module_name}",
        "",
        summary,
        "",
        "> 本页由 `scripts/gen_api_docs.py` 从模块 `__all__` 自动生成,请勿手改。",
        "> 新增或删除公开符号:先改模块 `__all__` 与 `tests/test_public_api.py` 快照,",
        "> 再重新生成本页。",
        "",
        f"::: mainspring.{module_name}",
        "    options:",
        "      members:",
    ]
    lines.extend(f"        - {name}" for name in names)
    lines.append("")
    return "\n".join(lines)


def render_index(modules: list[str]) -> str:
    """渲染索引页:模块表(内容摘要 + 公开符号数)+ 顶层重导出指引;同样被逐字比对。"""
    lines = [
        "# API 参考",
        "",
        "每条公开 API 都有类型签名文档:页面由 `scripts/gen_api_docs.py` 读取模块 `__all__`",
        "自动生成,与 `tests/test_public_api.py` 的公开 API 快照同源。",
        "符号增删必须两处同时改,否则 CI 变红。",
        "",
        "| 模块 | 内容 | 公开符号数 |",
        "|---|---|---|",
    ]
    for module_name in modules:
        summary = MODULE_SUMMARY.get(module_name, "")
        count = len(module_all(module_name))
        lines.append(f"| [`mainspring.{module_name}`]({module_name}.md) | {summary} | {count} |")
    lines.extend(
        [
            "",
            "## 顶层重导出(≤20 符号)",
            "",
            "日常调用只需要 `from mainspring import ...`:",
            "",
            "```python",
            "from mainspring import Agent, Runner, Message, ToolCall, ToolResult, Usage, tool",
            "```",
            "",
            "完整清单见 [`mainspring.__all__`](../concepts/l1-vocabulary.md) "
            "的「顶层重导出预算」一节。",
            "",
        ]
    )
    return "\n".join(lines)


def generate(output_dir: Path = API_DIR) -> list[Path]:
    """生成全部 API 页面,返回写入的文件清单(已存在且非本脚本产物的页面会被移除)。"""
    modules = top_level_modules()
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    expected_names = {f"{module_name}.md" for module_name in modules} | {"index.md"}
    for stale in sorted(output_dir.glob("*.md")):
        if stale.name not in expected_names:
            stale.unlink()
    for module_name in modules:
        page = output_dir / f"{module_name}.md"
        page.write_text(
            render_module_page(module_name, module_all(module_name)),
            encoding="utf-8",
        )
        written.append(page)
    index = output_dir / "index.md"
    index.write_text(render_index(modules), encoding="utf-8")
    written.append(index)
    return written


def _diff(output_dir: Path) -> list[str]:
    """返回「仓库内容与重新生成结果」的差异描述;空列表 = 一致。"""
    modules = top_level_modules()
    expected = {"index.md": render_index(modules)}
    for module_name in modules:
        expected[f"{module_name}.md"] = render_module_page(module_name, module_all(module_name))
    actual_files = {path.name for path in output_dir.glob("*.md")}
    problems: list[str] = []
    for name in sorted(actual_files - set(expected)):
        problems.append(f"多余页面:{name}(模块已删除或改名?)")
    for name in sorted(set(expected) - actual_files):
        problems.append(f"缺页:{name}(运行 scripts/gen_api_docs.py)")
    for name, text in expected.items():
        path = output_dir / name
        if path.exists() and path.read_text(encoding="utf-8") != text:
            problems.append(f"内容漂移:{name}(__all__ 变了但文档没重新生成)")
    return problems


def main(argv: list[str] | None = None) -> int:
    """CLI 入口。默认模式写盘生成;--check 只对比不落盘,差异逐条打到 stderr 并返回 1。

    CI 挂 --check,本地修文档跑默认模式——同一个渲染函数,校验通过必然等价于重新生成。
    """
    parser = argparse.ArgumentParser(description="生成 mainspring API 参考页面")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验 docs/api 是否与代码一致,不写文件(CI 用)",
    )
    args = parser.parse_args(argv)
    if args.check:
        problems = _diff(API_DIR)
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            print(
                "API 参考与代码不一致:运行 `uv run --no-sync python scripts/gen_api_docs.py`",
                file=sys.stderr,
            )
            return 1
        print(f"API 参考一致:{len(top_level_modules())} 个模块页面")
        return 0
    written = generate()
    print(f"已生成 {len(written)} 个页面 -> {API_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
