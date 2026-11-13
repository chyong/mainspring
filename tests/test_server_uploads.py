"""T15-⑤ POST /uploads 验收:multipart 落盘 workspace + 路径清洗 + 重名递增。

上传是「文件进 workspace」的装配层通道:响应的 `uploads/<name>` 相对路径模型
拿去调 read_file 即可,core 的消息模型(纯文本 Part)零改动。真二进制多模态
(图像 Part 进上下文)不在此卡范围——core Part 支持另立卡。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from mainspring_server import create_app


def _client(tmp_path: Any) -> AsyncClient:
    app = create_app(uploads_dir=tmp_path / "uploads")
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_upload_saves_files_and_returns_model_readable_paths(tmp_path: Any) -> None:
    """正常路径:两个文件落盘 uploads/,响应 path 是相对 root 的模型可用路径。"""
    async with _client(tmp_path) as client:
        response = await client.post(
            "/uploads",
            files=[
                ("files", ("a.txt", b"hello", "text/plain")),
                ("files", ("b.md", b"# title", "text/markdown")),
            ],
        )
    assert response.status_code == 201
    payload = response.json()
    assert [item["name"] for item in payload["files"]] == ["a.txt", "b.md"]
    first = payload["files"][0]
    assert {key: first[key] for key in ("name", "path", "size")} == {
        "name": "a.txt",
        "path": "uploads/a.txt",
        "size": 5,
    }
    # T22:文本附件同时产出 UTF-8 解析副本,模型读 text_path
    assert first["readable"] is True
    assert first["kind"] == "text"
    assert first["text_path"] == "uploads/a.txt.parsed.txt"
    assert (tmp_path / "uploads" / "a.txt").read_bytes() == b"hello"
    assert (tmp_path / "uploads" / "a.txt.parsed.txt").read_text(encoding="utf-8") == "hello"
    assert (tmp_path / "uploads" / "b.md").read_bytes() == b"# title"


async def test_upload_duplicate_names_increment_without_overwrite(tmp_path: Any) -> None:
    """重名自动递增 a-1.txt,已存在文件字节不被覆盖。"""
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads" / "a.txt").write_bytes(b"original")
    async with _client(tmp_path) as client:
        response = await client.post(
            "/uploads",
            files=[("files", ("a.txt", b"new-1", "text/plain"))],
        )
        response2 = await client.post(
            "/uploads",
            files=[("files", ("a.txt", b"new-2", "text/plain"))],
        )
    assert response.json()["files"][0]["name"] == "a-1.txt"
    assert response2.json()["files"][0]["name"] == "a-2.txt"
    assert (tmp_path / "uploads" / "a.txt").read_bytes() == b"original"


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("../evil.txt", "evil.txt"),  # POSIX 目录遍历
        ("..\\evil.txt", "evil.txt"),  # Windows 目录遍历
        ("sub/dir/notes.md", "notes.md"),  # 路径成分剥掉只留 basename
    ],
)
async def test_upload_strips_path_traversal(tmp_path: Any, raw_name: str, expected: str) -> None:
    """客户端 filename 不可信:含路径成分的一律剥到 basename,落盘只在 uploads/ 内。"""
    async with _client(tmp_path) as client:
        response = await client.post("/uploads", files=[("files", (raw_name, b"x", "text/plain"))])
    assert response.status_code == 201
    assert response.json()["files"][0]["name"] == expected
    stored = sorted(p.name for p in (tmp_path / "uploads").iterdir())
    assert stored == sorted([expected, f"{expected}.parsed.txt"])


async def test_upload_rejects_oversize_and_blank_names(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超限 413(上限 monkeypatch 到 8 字节避免真传 10MB);空文件名 422。"""
    import mainspring_server.app as app_module

    monkeypatch.setattr(app_module, "MAX_UPLOAD_BYTES", 8)
    async with _client(tmp_path) as client:
        oversize = await client.post(
            "/uploads", files=[("files", ("big.txt", b"123456789", "text/plain"))]
        )
        blank = await client.post("/uploads", files=[("files", ("", b"x", "text/plain"))])
        dotdot = await client.post("/uploads", files=[("files", ("..", b"x", "text/plain"))])
    assert oversize.status_code == 413
    assert blank.status_code == 422
    assert dotdot.status_code == 422


async def test_uploads_dir_none_keeps_skeleton_501() -> None:
    """未注入 uploads_dir = 骨架态:501 占位,不假成功。"""
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/uploads", files=[("files", ("a.txt", b"x", "text/plain"))])
    assert response.status_code == 501
    assert response.json()["detail"].startswith("未实现")
