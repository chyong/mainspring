"""T15-⑥ web 工具验收:web_search / web_fetch(monkeypatch,不真联网)。

两条硬验收线:DDG 结果页解析(含重定向 uddg 还原)与 SSRF 防线(私网 /
回环 / 链路本地一律在 urlopen 之前拒绝——防线在解析层,不在 HTTP 层)。
网络出口经 monkeypatch urlopen / getaddrinfo 替换,CI 无网可跑。
"""

from __future__ import annotations

import socket
from typing import Any

import pytest
from mainspring_coding_tools import (
    SafetyPolicy,
    build_coding_tools,
    build_web_tools,
    web_fetch_payload,
    web_search_payload,
)


class _FakeResponse:
    """urllib 响应替身:context manager + geturl + headers,口径同真实响应。"""

    def __init__(
        self,
        body: bytes,
        *,
        final_url: str = "https://example.com/final",
        content_type: str = "text/html; charset=utf-8",
    ) -> None:
        self._body = body
        self._final_url = final_url
        self.headers = {"Content-Type": content_type}

    def geturl(self) -> str:
        return self._final_url

    def read(self, size: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


@pytest.fixture
def install_urlopen(monkeypatch: pytest.MonkeyPatch):
    """替换 urllib.request.urlopen:记录请求 URL,返回预置响应体,零真实出网。"""
    calls: list[tuple[str, float]] = []

    def install(body: bytes, *, content_type: str = "text/html; charset=utf-8"):
        def handler(request: Any, timeout: float = 0.0) -> _FakeResponse:
            calls.append((request.full_url, timeout))
            return _FakeResponse(body, content_type=content_type)

        monkeypatch.setattr("urllib.request.urlopen", handler)
        return calls

    return install


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch):
    """getaddrinfo 替身:example.com 系一律解析成公网 IP,防测试真发 DNS。"""
    public = [(socket.AF_INET, None, None, None, ("93.184.216.34", 0))]
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: public)


_DDG_HTML = """
<html><body>
<div class="result">
  <h2><a rel="nofollow" class="result__a"
     href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=abc">
     Example <b>A</b></a></h2>
  <a class="result__snippet" href="x">First <em>snippet</em> text</a>
</div>
<a rel="nofollow" class="result__a" href="https://direct.example.com/b">Direct B</a>
<a class="result__snippet" href="x">Second snippet</a>
</body></html>
"""


def test_web_search_parses_and_decodes_redirect(install_urlopen) -> None:
    """解析 DDG 结果页:重定向包装还原真实 URL,标题 / 摘要剥内联标签。"""
    calls = install_urlopen(_DDG_HTML.encode("utf-8"))
    payload = web_search_payload(query="mainspring", max_results=5)
    assert payload["count"] == 2
    first = payload["results"][0]
    assert first["url"] == "https://example.com/a"  # uddg 参数解码
    assert first["title"] == "Example A"
    assert "snippet" in first["snippet"]
    assert payload["results"][1]["url"] == "https://direct.example.com/b"
    assert calls[0][0].startswith("https://html.duckduckgo.com/html/")


def test_web_search_respects_max_results_and_validates(install_urlopen) -> None:
    install_urlopen(_DDG_HTML.encode("utf-8"))
    assert web_search_payload(query="x", max_results=1)["count"] == 1
    with pytest.raises(ValueError, match="max_results"):
        web_search_payload(query="x", max_results=0)


_PAGE = """
<html><head><title>My Page</title><style>body{color:red}</style></head>
<body><script>alert(1)</script><h1>Hello</h1><p>World content</p></body></html>
"""


def test_web_fetch_strips_script_and_extracts_title(install_urlopen, fake_dns) -> None:
    """抓取正文:script/style 剥净,标题提取,final_url / truncated 如实。"""
    install_urlopen(_PAGE.encode("utf-8"))
    payload = web_fetch_payload(url="https://example.com/page")
    assert payload["title"] == "My Page"
    assert "alert(1)" not in payload["text"]
    assert "Hello" in payload["text"] and "World content" in payload["text"]
    assert payload["final_url"] == "https://example.com/final"
    assert payload["truncated"] is False


def test_web_fetch_truncates_with_flag(install_urlopen, fake_dns) -> None:
    install_urlopen(b"<html><body>abcdefghij klmno</body></html>")
    payload = web_fetch_payload(url="https://example.com/", max_chars=5)
    assert payload["text"] == "abcde"
    assert payload["truncated"] is True


@pytest.mark.parametrize(
    ("url", "ip"),
    [
        ("http://127.0.0.1/x", "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data", "169.254.169.254"),
        ("http://192.168.1.1/", "192.168.1.1"),
        ("http://10.0.0.5/", "10.0.0.5"),
    ],
)
def test_fetch_rejects_private_targets(monkeypatch: pytest.MonkeyPatch, url: str, ip: str) -> None:
    """SSRF 硬验收:私网 / 回环 / 链路本地在 urlopen 之前拒绝(防线在解析层)。"""
    fake = [(socket.AF_INET, None, None, None, (ip, 0))]
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: fake)

    def _must_not_open(request: Any, timeout: float = 0.0) -> None:
        raise AssertionError(f"urlopen 不该被调用:{url}")

    monkeypatch.setattr("urllib.request.urlopen", _must_not_open)
    with pytest.raises(ValueError, match="非公网"):
        web_fetch_payload(url=url)


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x"])
def test_fetch_rejects_non_http_schemes(url: str) -> None:
    """scheme 白名单在 DNS 解析之前(空主机名 / 非网络 scheme 直接拒)。"""
    with pytest.raises(ValueError, match="http/https"):
        web_fetch_payload(url=url)


def test_web_tools_registered_in_coding_toolset(tmp_path: Any) -> None:
    """装配面:build_coding_tools 全集包含 web 工具,名称与 schema 就位。"""
    names = [item.spec.name for item in build_coding_tools(SafetyPolicy(tmp_path))]
    assert "web_search" in names and "web_fetch" in names
    tools = build_web_tools()
    assert [item.spec.name for item in tools] == ["web_search", "web_fetch"]
