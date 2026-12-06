"""T10-1:workspace 手写名单的目录一致性守卫。

import-linter 的三处名单已由 ``test_memory_backends.py`` 的用例盯住;本模块补另外
两处同样手写的名单——根 pyproject 的 ``dev`` 组与 ``[tool.uv.sources]`` 映射,
并顺手守住「外挂零第三方运行时依赖」红线。手写名单必然漂移(M8 踩过),新增外挂
漏登记就得红,而不是等某天 ``uv sync --frozen`` 在 CI 里莫名其妙少装一个包。
"""

from __future__ import annotations

import importlib
import tomllib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
EXTRAS_ROOT = REPO_ROOT / "extras"


def _root_config() -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _extras() -> list[tuple[str, dict[str, Any]]]:
    """按目录枚举外挂,包名以各自 pyproject 为准(不以目录名猜)。"""
    packages: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(EXTRAS_ROOT.iterdir()):
        manifest = path / "pyproject.toml"
        if path.is_dir() and manifest.exists():
            config = tomllib.loads(manifest.read_text(encoding="utf-8"))
            packages.append((config["project"]["name"], config))
    return packages


def test_dev_group_and_sources_cover_every_extra() -> None:
    """裸 `uv sync` 一键装齐的前提:每个外挂都在 dev 组且有 workspace 映射。

    dev 组条目允许带 extras 标注(如 ``mainspring-memory[postgres]``——T15-⑭ 记忆
    pg 档的可选依赖随 dev 一并装齐),归属判断按剥离标注后的裸包名对齐。
    """
    root = _root_config()
    dev = {str(dep).split("[", maxsplit=1)[0] for dep in root["dependency-groups"]["dev"]}
    sources = root["tool"]["uv"]["sources"]
    members = root["tool"]["uv"]["workspace"]["members"]

    assert "extras/*" in members
    for name, _ in _extras():
        assert name in dev, f"外挂 {name} 未登记进 dev 组:裸 uv sync 会漏装"
        assert sources.get(name) == {"workspace": True}, f"外挂 {name} 缺 uv.sources workspace 映射"


def test_extras_depend_on_core_and_new_extra_needs_no_third_party() -> None:
    """外挂一律依赖 core;M9 新外挂的工具实现全 stdlib,零第三方运行时依赖。

    口径别放大:``mainspring-otel`` 自带 opentelemetry-api 是 M3 既有的合规例外
    (OTel 协议 SDK 本体的依赖),本卡红线只约束新交付的 coding-tools。误写成
    「全仓任何外挂不许有第三方依赖」会把历史例外判红,守卫自己先失真。
    """
    for name, config in _extras():
        assert "mainspring-agent" in config["project"]["dependencies"], f"外挂 {name} 未依赖 core"
    coding_tools = dict(_extras())["mainspring-coding-tools"]
    assert coding_tools["project"]["dependencies"] == ["mainspring-agent"], (
        "mainspring-coding-tools 引入了第三方运行时依赖:工具实现应全走 stdlib"
    )


def test_coding_tools_package_is_installable() -> None:
    """包必须能被裸 uv sync 收编后导入(import-linter 也靠它),公开面随卡演进。"""
    module = importlib.import_module("mainspring_coding_tools")
    exported = getattr(module, "__all__", None)
    assert isinstance(exported, list)
    assert "build_read_tools" in exported
    assert "M9" in (module.__doc__ or "")
