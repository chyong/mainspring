"""T13-1:server 自持 web 构建产物(可选静态挂载)。

桌面壳(Tauri)只做生命周期粘合的前提:server 注入 ``--web-dist`` 后自己把
UI 发出来,壳开窗指向即可,web 端零改动。三条验收:静态面可达(index.html /
资源);API 路由优先不被遮蔽;未注入时行为与 T12 全程一致(零影响)。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from mainspring_server import create_app


def _make_client(tmp_path: Path, static_dir: Path | None) -> TestClient:
    app = create_app(static_dir=static_dir)
    return TestClient(app)


def test_static_dir_serves_web_and_api_takes_precedence(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>mainspring</title>", encoding="utf-8")
    (assets / "app.js").write_text("console.log(1)\n", encoding="utf-8")

    client = _make_client(tmp_path, dist)
    # "/" 与深路径落 index.html(html=True SPA 口径)
    assert client.get("/").status_code == 200
    assert "mainspring" in client.get("/").text
    assert client.get("/assets/app.js").status_code == 200
    # API 路由优先:协议面不被静态面遮蔽(骨架档 501 占位 = 路由已命中)
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/sessions").status_code == 501
    assert client.get("/runs/ghost/pending").status_code == 501


def test_no_static_dir_keeps_t12_behavior(tmp_path: Path) -> None:
    client = _make_client(tmp_path, None)
    assert client.get("/healthz").json()["status"] == "ok"
    assert client.get("/").status_code == 404  # 无 UI 可发,零默认行为


def test_static_dir_missing_is_explicit_error(tmp_path: Path) -> None:
    # 装配错误显式失败,不静默(与缺引擎不静默降级同口径);
    # StaticFiles(directory=不存在) 抛 RuntimeError(B017 禁盲捕 Exception,按类型断言)
    import pytest

    with pytest.raises(RuntimeError, match=r"does not exist|not exist"):
        create_app(static_dir=tmp_path / "not-exist")
