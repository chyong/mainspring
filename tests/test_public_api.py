"""T0-3:公开 API 预算守卫——core 公开符号快照。

规则:
- core 公开 API ≤ 20 符号(预算断言);
- 新增公开符号必须显式修改本文件的 EXPECTED_ALL,快照不一致即红,review 可见;
- 未列入 ``__all__`` 的符号不得出现在包的公开运行时表面(dir 去除 dunder/私有后必须为空)。
"""

import mainspring

# 符号快照:任何公开 API 变更都必须同步修改这里(与 core/__init__.py 的 __all__ 对齐)。
EXPECTED_ALL: list[str] = []


def test_all_matches_snapshot() -> None:
    assert sorted(mainspring.__all__) == sorted(EXPECTED_ALL), (
        "core 公开 API 快照不一致:请同步更新 tests/test_public_api.py 的 EXPECTED_ALL "
        "与 core/__init__.py 的 __all__,并在 review 中说明新增理由"
    )


def test_public_api_budget() -> None:
    assert len(mainspring.__all__) <= 20, (
        f"公开 API 预算超限:{len(mainspring.__all__)} > 20,新增前请先论证并收敛既有符号"
    )


def test_no_undeclared_public_names() -> None:
    undeclared = [
        name
        for name in dir(mainspring)
        if not name.startswith("_") and name not in mainspring.__all__
    ]
    assert undeclared == [], f"未列入 __all__ 的公开符号:{undeclared}"
