"""T5-1 文档守卫:API 参考必须与 __all__ 快照逐项一致,漂移即红。

三道闸:
1. 页面覆盖:docs/api 的模块页集合 == EXPECTED_MODULE_ALL;
2. 页面内容:每页 members 清单 == 该模块 __all__,且与重新生成结果逐字一致;
3. 导航完整:mkdocs.yml 里的每个文件都存在,每个 API 页都进了 nav。

为什么不是「文档里提了一句就算」:mkdocstrings 的 members 列表决定实际渲染哪些对象,
少一个符号页面就少一节,而构建仍然成功——只有逐字比对能发现。
"""

from __future__ import annotations

from pathlib import Path

import yaml
from test_public_api import EXPECTED_MODULE_ALL, EXPECTED_TOP_LEVEL

from scripts.gen_api_docs import API_DIR, _diff, module_all, render_module_page, top_level_modules

ROOT = Path(__file__).resolve().parents[1]


def _nav_files(node: object) -> list[str]:
    """把 mkdocs nav(嵌套 dict / list / str)拍平成文件路径列表。"""
    if isinstance(node, str):
        return [node]
    if isinstance(node, list):
        return [path for item in node for path in _nav_files(item)]
    if isinstance(node, dict):
        return [path for value in node.values() for path in _nav_files(value)]
    raise AssertionError(f"无法解析的 nav 节点:{node!r}")


def test_api_pages_cover_snapshot_modules() -> None:
    assert sorted(top_level_modules()) == sorted(EXPECTED_MODULE_ALL), (
        "docs/api 覆盖的模块与 EXPECTED_MODULE_ALL 不一致:新增模块要同时登记快照并重新生成文档"
    )


def test_api_docs_are_up_to_date() -> None:
    problems = _diff(API_DIR)
    assert problems == [], "\n".join(problems) + "\n请运行 scripts/gen_api_docs.py"


def test_every_public_symbol_is_rendered() -> None:
    for module_name, expected in EXPECTED_MODULE_ALL.items():
        page = API_DIR / f"{module_name}.md"
        assert page.exists(), f"缺 API 页面:{page}"
        text = page.read_text(encoding="utf-8")
        declared = module_all(module_name)
        assert sorted(declared) == sorted(expected), (
            f"mainspring.{module_name} 的 __all__ 与快照不一致(先修 T0-3 快照)"
        )
        for name in expected:
            assert f"        - {name}" in text, (
                f"docs/api/{module_name}.md 没有渲染 {module_name}.{name};请重新生成文档"
            )
        # 页面正文必须与生成器输出逐字一致(防手改导致漂移)
        assert text == render_module_page(module_name, declared)


def test_top_level_re_exports_are_documented_somewhere() -> None:
    # 顶层 20 符号必须都能在某个模块页找到(否则 from mainspring import X 无文档可查)
    documented = {name for module_name in EXPECTED_MODULE_ALL for name in module_all(module_name)}
    missing = sorted(set(EXPECTED_TOP_LEVEL) - documented)
    assert missing == [], f"顶层重导出符号没有落在任何模块 __all__ 中:{missing}"


def _load_config() -> object:
    # mkdocs.yml 用 !!python/name: 标记 pymdownx 的 mermaid 自定义围栏;
    # 这里只读 nav,把该标签当普通字符串即可,不执行任何对象导入。
    loader = yaml.SafeLoader
    loader.add_multi_constructor(
        "tag:yaml.org,2002:python/name:", lambda _loader, suffix, _node: suffix
    )
    return yaml.load((ROOT / "mkdocs.yml").read_text(encoding="utf-8"), Loader=loader)


def test_mkdocs_nav_is_complete() -> None:
    config = _load_config()
    assert isinstance(config, dict)
    nav_files = _nav_files(config["nav"])
    for path in nav_files:
        assert (ROOT / "docs" / path).exists(), f"mkdocs.yml 指向不存在的文档:{path}"
    for module_name in EXPECTED_MODULE_ALL:
        api_path = f"api/{module_name}.md"
        assert api_path in nav_files, f"API 页面未进导航:{api_path}"
    assert "api/index.md" in nav_files
