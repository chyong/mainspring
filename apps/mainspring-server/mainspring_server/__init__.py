"""mainspring-server:AG-UI 服务层应用层(M10,ADR-015)。

**它不是外挂,也不发 PyPI**:``apps/`` 是「把 core + extras 装配成产品」的一层,
只有单向依赖箭头 ``apps → core / extras``;core 与任何外挂都不许反向 import 它
(import-linter 第 4 契约)。发布流 ``.github/workflows/release.yml`` 的 ``uv build``
只构建根包 ``mainspring``,本层不进 wheel / sdist。

公开面很小:``create_app()`` 是唯一的 ASGI 入口,路由按五组划分,后续卡逐组填实现。
"""

from __future__ import annotations

from .app import AUTH_TOKEN_ENV, create_app

__all__ = ["AUTH_TOKEN_ENV", "create_app"]
