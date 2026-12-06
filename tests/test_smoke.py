"""CI 冒烟(T0-2):包可导入、版本号与包元数据一致。

同时为覆盖率门禁(--cov-fail-under=85)提供基准:骨架模块仅含文档串,
导入即 100% 覆盖;后续卡片新增逻辑时由此自然增长测试。
"""

import mainspring


def test_version_matches_package_metadata() -> None:
    from importlib.metadata import PackageNotFoundError, version

    try:
        assert mainspring.__version__ == version("mainspring-agent")
    except PackageNotFoundError:  # pragma: no cover - 仅在未安装直接跑测试时触发
        raise AssertionError("mainspring 未安装,请先 uv sync") from None
