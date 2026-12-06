"""T11-1:应用层骨架边界(workspace / import-linter / 发布流 / 五组路由 501)。

CI 禁网:全部走 FastAPI TestClient 进程内调用,不起端口、不发请求。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_ROUTES = {
    ("GET", "/healthz"),
    ("POST", "/runs"),
    ("GET", "/runs/{run_id}/events"),
    ("POST", "/sessions"),
    ("GET", "/sessions"),
    ("GET", "/sessions/{session_id}"),
    ("GET", "/sessions/{session_id}/history"),
    ("DELETE", "/sessions/{session_id}"),
    ("GET", "/runs/{run_id}/pending"),
    ("POST", "/runs/{run_id}/approve"),
    ("POST", "/runs/{run_id}/deny"),
    ("POST", "/uploads"),  # T15-⑤ 文件上传(未注入 uploads_dir = 501 占位)
}

_NOT_IMPLEMENTED = {
    ("POST", "/runs"),
    ("GET", "/runs/{run_id}/events"),
    ("POST", "/sessions"),
    ("GET", "/sessions"),
    ("GET", "/sessions/{session_id}"),
    ("DELETE", "/sessions/{session_id}"),
    ("GET", "/runs/{run_id}/pending"),
    ("POST", "/runs/{run_id}/approve"),
    ("POST", "/runs/{run_id}/deny"),
    ("POST", "/uploads"),
}


def _root_config() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_app_layer_is_a_workspace_member_with_explicit_dependencies() -> None:
    root = _root_config()
    members = root["tool"]["uv"]["workspace"]["members"]
    assert "extras/*" in members and "apps/*" in members
    assert "mainspring-server" in root["dependency-groups"]["dev"]
    assert root["tool"]["uv"]["sources"]["mainspring-server"] == {"workspace": True}
    assert "mainspring_server" in root["tool"]["importlinter"]["root_packages"]

    app_config = tomllib.loads(
        (ROOT / "apps" / "mainspring-server" / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert app_config["tool"]["uv"]["build-backend"]["module-name"] == "mainspring_server"
    deps = app_config["project"]["dependencies"]
    assert "mainspring-agent" in deps and "mainspring-coding-tools" in deps
    assert any(item.startswith("fastapi") for item in deps)
    assert any(item.startswith("uvicorn") for item in deps)


def test_apps_are_out_of_the_pypi_release_flow() -> None:
    """发布配置零改动佐证:release.yml 只构建根包,不含 apps/ 路径或 --all。"""
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "uv build" in workflow
    assert "apps/" not in workflow
    assert "--all" not in workflow
    assert "mainspring-server" not in workflow
    assert (ROOT / "docs" / "adr" / "ADR-015-apps-layer-boundary.md").exists()


def test_mypy_strict_scope_covers_core_and_apps() -> None:
    """口径显式声明而非静默降档:实测通过 strict 的包才纳入门禁(ADR-015 第 5 条)。

    守卫含义:files 必须恰好覆盖 core + 全部已纳管应用 / 外挂;新增包时要么实测过
    strict 后加进名单,要么在 ADR 显式声明排除理由,不许悄悄少扫。coding-tools
    在 P1-2 补齐 shim 与类型后纳入。
    """
    assert _root_config()["tool"]["mypy"]["files"] == [
        "core",
        "apps/mainspring-server",
        "extras/mainspring-coding-tools",
    ]
    adr = (ROOT / "docs" / "adr" / "ADR-015-apps-layer-boundary.md").read_text(encoding="utf-8")
    assert "mypy strict 口径" in adr and "不许静默降档" in adr


def test_five_route_groups_are_registered_and_unimplemented_ones_are_501() -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from mainspring_server import create_app

    app = create_app()
    # Starlette 1.10 起 include_router 生成懒挂载的 _IncludedRouter,app.routes 不再平铺
    # 子路由;断言 OpenAPI 的 paths(公开契约面)而不是框架内部对象,升级 SDK 不会假红。
    registered = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method.upper() in {"GET", "POST", "DELETE"}
    }
    assert registered == EXPECTED_ROUTES

    client = TestClient(app)
    health = client.get("/healthz")
    assert health.status_code == 200
    # 版本断言引用常量而不是写死数字:发版只需改 app.py 一处,用例不再跟着漂
    from mainspring_server.app import APP_VERSION

    assert health.json() == {
        "status": "ok",
        "app": "mainspring-server",
        "version": APP_VERSION,
    }

    placeholders = [
        # T11-3 起带 RunRequest 校验,须合法 body 才进 501 分支
        ("POST", "/runs", {"json": {"message": "hi"}}),
        ("GET", "/runs/run_1/events", None),
        ("POST", "/sessions", {"json": {}}),  # session_id 可选,空 body 即缺省登记
        ("GET", "/sessions", None),
        ("GET", "/sessions/s1", None),
        ("DELETE", "/sessions/s1", None),
        ("GET", "/runs/run_1/pending", None),
        # T11-5 起带 ApprovalDecision 校验,须合法 body 才进 501 分支
        ("POST", "/runs/run_1/approve", {"json": {"call_id": "c1"}}),
        ("POST", "/runs/run_1/deny", {"json": {"call_id": "c1"}}),
        # T15-⑤ multipart 校验,须合法文件体才进 501 分支
        ("POST", "/uploads", {"files": {"files": ("a.txt", b"x")}}),
    ]
    assert len(placeholders) == len(_NOT_IMPLEMENTED)
    for method, path, kwargs in placeholders:
        response = client.request(method, path, **(kwargs or {}))
        assert response.status_code == 501, f"{method} {path} 不该假装成功"
        assert response.json()["implemented"] is False
        detail = response.json()["detail"]
        assert "T11-" in detail or "T15-" in detail
