"""T2-8:CI 全程禁网(录制回放的前提,不只是约定)。

所有用例都在 `block_network()` 里跑:哪天有人给某个用例加了真实 API 调用,
这里会先红,而不是让 CI 悄悄花掉一笔钱、或者在无密钥的环境里随机失败。
需要出网的验收(真机冒烟)按计划留给人工勾选,不进 CI。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from mainspring.testing import block_network


@pytest.fixture(autouse=True)
def _no_network() -> Iterator[None]:
    # autouse:禁网是本包所有用例的默认环境,不靠用例自觉挂标记
    with block_network():
        yield
