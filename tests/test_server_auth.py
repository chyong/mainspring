"""T11-6:单机令牌鉴权 + CORS 开发模式 + 令牌不进仓库守卫。

口径:Bearer token 经环境变量注入(显式参数优先),本地回环默认可关;
/healthz 是存活探针放行;CORS 仅装配层显式注入(开发模式),不默认放开。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mainspring_server import AUTH_TOKEN_ENV, create_app

ROOT = Path(__file__).resolve().parents[1]


def test_missing_or_wrong_token_returns_401_and_healthz_passes() -> None:
    """无令牌请求 401;探针放行;令牌正确才进路由(骨架态 501 即已穿透鉴权)。"""
    app = create_app(auth_token="secret-token-123")
    client = TestClient(app)

    denied = client.get("/sessions")
    assert denied.status_code == 401
    assert "Bearer" in denied.json()["detail"]

    wrong = client.get("/sessions", headers={"Authorization": "Bearer wrong-token"})
    assert wrong.status_code == 401

    probe = client.get("/healthz")  # 存活探针不带令牌也放行
    assert probe.status_code == 200

    ok = client.get("/sessions", headers={"Authorization": "Bearer secret-token-123"})
    assert ok.status_code == 501  # 骨架态占位:鉴权已过,进到未实现路由


def test_auth_env_name_is_correctly_spelled() -> None:
    """P2-2:环境变量名拼写回归守卫(历史误写为 MAINTSPRING)。"""
    assert AUTH_TOKEN_ENV == "MAINSPRING_AUTH_TOKEN"


def test_static_ui_and_docs_load_without_token(tmp_path: Path) -> None:
    """P0-1:开鉴权后静态面必须可加载(否则 index.html 也 401),协议面仍拦。"""
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>mainspring</title>", encoding="utf-8")
    (assets / "app.js").write_text("console.log(1)\n", encoding="utf-8")

    client = TestClient(create_app(auth_token="secret-token-123", static_dir=dist))
    # 前端入口 / 资源 / SPA 深路径 / 文档:无令牌放行
    assert client.get("/").status_code == 200
    assert "mainspring" in client.get("/").text
    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    # 协议面:缺令牌一律 401(静态面放行不得放宽 API)
    assert client.get("/sessions").status_code == 401
    assert client.post("/runs", json={"message": "hi"}).status_code == 401
    # CORS 预检不拦(否则浏览器预检在鉴权层就 401)
    assert client.options("/sessions").status_code != 401


def test_auth_off_by_default_env_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """本地回环默认可关:不设 env / 不传参数 = 无鉴权;env 注入即启用。"""
    off = TestClient(create_app())
    assert off.get("/sessions").status_code == 501  # 直接进路由,不拦

    monkeypatch.setenv(AUTH_TOKEN_ENV, "env-token-456")
    on = TestClient(create_app())
    assert on.get("/sessions").status_code == 401
    ok = on.get("/sessions", headers={"Authorization": "Bearer env-token-456"})
    assert ok.status_code == 501

    # 显式参数优先于 env:传 None 也压不过 env 是「未显式」语义——显式传值即覆盖
    explicit = TestClient(create_app(auth_token="param-token-789"))
    assert explicit.get("/sessions").status_code == 401
    assert (
        explicit.get("/sessions", headers={"Authorization": "Bearer param-token-789"}).status_code
        == 501
    )


def test_cors_only_in_dev_mode() -> None:
    """CORS 仅开发模式放开 localhost:装配注入才装中间件,缺省不放开。"""
    dev = TestClient(create_app(cors_origins=["http://localhost:5173", "http://127.0.0.1:5173"]))
    preflight = dev.options(
        "/sessions",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight.headers.get("access-control-allow-origin") == "http://localhost:5173"

    prod = TestClient(create_app())
    plain = prod.options(
        "/sessions",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in plain.headers


def test_no_hardcoded_token_lands_in_repo() -> None:
    """密钥扫描守卫:apps 层源码零硬编码令牌(16+ 位疑似密钥字面量即红)。"""
    offenders: list[str] = []
    for path in (ROOT / "apps").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        # 命中形如 token = "xxxx..."(16+ 位)或 Bearer <16+ 位字面量> 的赋值
        if re.search(r"(?i)(token|secret|api_key)\s*=\s*[\"'][A-Za-z0-9_\-]{16,}[\"']", source):
            offenders.append(str(path))
    assert offenders == [], f"发现硬编码令牌:{offenders};令牌只允许经环境变量注入"
