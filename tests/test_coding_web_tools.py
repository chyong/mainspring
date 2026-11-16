"""T15-⑥ web 工具验收:web_search / web_fetch(monkeypatch,不真联网)。

两条硬验收线:DDG 结果页解析(含重定向 uddg 还原)与 SSRF 防线(私网 /
回环 / 链路本地一律在 urlopen 之前拒绝——防线在解析层,不在 HTTP 层)。
网络出口经 monkeypatch urlopen / getaddrinfo 替换,CI 无网可跑。
T15-⑪ REST 重试:瞬时故障(网络异常 / 5xx / 429)抛 ToolRetryError,
配合幂等声明由 core 执行管道按 RetryPolicy 退避重试;4xx 永久故障不重试。
T23 双改动:Bing 搜索后端(默认 bing,大陆 DDG 被墙)+ connect 探测快速
失败(端点不可达 5s 判死,ValueError 不进重试循环)。
"""

from __future__ import annotations

import importlib
import socket
import urllib.error
from typing import Any

import pytest
from mainspring.errors import ToolRetryError
from mainspring.types import ToolCall
from mainspring_coding_tools import (
    DEFAULT_FETCH_MAX_CHARS,
    SafetyPolicy,
    build_coding_tools,
    build_web_tools,
    web_fetch_payload,
    web_search_payload,
)
from mainspring_coding_tools.web import _relevance_note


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


class _FakeSocket:
    """connect 探测替身:context manager 形态,连通即返回。"""

    def __enter__(self) -> _FakeSocket:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def fake_probe(monkeypatch: pytest.MonkeyPatch):
    """网络替身(autouse):getaddrinfo 解析成公网 IP + connect 探测全通。

    T23 后 web_search 也走 _assert_public_http(校验 + 探测),不替身必撞
    conftest 的 block_network。个别测试(SRRF 拒绝 / 探测失败)局部再覆盖。
    """
    public = [(socket.AF_INET, None, None, None, ("93.184.216.34", 0))]
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: public)
    monkeypatch.setattr("socket.create_connection", lambda *a, **k: _FakeSocket())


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
    payload = web_search_payload(query="mainspring", max_results=5, backend="duckduckgo")
    assert payload["count"] == 2
    first = payload["results"][0]
    assert first["url"] == "https://example.com/a"  # uddg 参数解码
    assert first["title"] == "Example A"
    assert "snippet" in first["snippet"]
    assert payload["results"][1]["url"] == "https://direct.example.com/b"
    assert calls[0][0].startswith("https://html.duckduckgo.com/html/")


_BING_HTML = """
<html><body>
<li class="b_algo"><h2><a target="_blank"
   href="https://www.bing.com/ck/a?!&amp;&amp;p=abc1&amp;u=a1aHR0cHM6Ly9leGFtcGxlLmNvbS8x&amp;ntb=1"
   h="ID=SERP,5116.2"><strong>Example</strong> A title</a></h2>
   <div class="b_caption"><p class="b_lineclamp2">First <b>snippet</b> text</p></div></li>
<li class="b_algo"><h2><a href="https://example.com/direct">Direct B</a></h2>
   <div class="b_caption"><p>Second snippet</p></div></li>
</body></html>
"""


def test_web_search_bing_backend_parses(install_urlopen) -> None:
    """T23 默认后端 bing:GET 带 ensearch=1(规避 cn.bing 单字宽化降级),
    b_algo 块解析,/ck/a 重定向包装还原真实 URL。"""
    calls = install_urlopen(_BING_HTML.encode("utf-8"))
    payload = web_search_payload(query="mainspring", max_results=5)  # 默认 backend=bing
    assert payload["count"] == 2
    first = payload["results"][0]
    assert first["url"] == "https://example.com/1"  # u=a1<base64> 解码还原
    assert first["title"] == "Example A title"  # <strong> 剥净
    assert first["snippet"] == "First snippet text"
    assert payload["results"][1]["url"] == "https://example.com/direct"  # 直接链接原样
    assert "ensearch=1" in calls[0][0]  # 国际版结果引擎(中文 query 不被宽化)


def test_web_search_bing_ck_url_decode_failure_falls_back() -> None:
    """u 参数解码失败兜底返回原 href,不炸解析(包装链仍可点击跟踪)。"""
    from mainspring_coding_tools.web import _result_url

    assert _result_url("https://www.bing.com/ck/a?!&u=a1%%%bad&ntb=1").startswith(
        "https://www.bing.com/ck/a"
    )
    assert _result_url("https://www.bing.com/ck/a?!&u=zzznot64") == (
        "https://www.bing.com/ck/a?!&u=zzznot64"
    )


def test_web_search_unknown_backend_rejected() -> None:
    """未知后端显式报错,不静默回落(与装配纪律同口径)。"""
    with pytest.raises(ValueError, match="未知搜索后端"):
        web_search_payload(query="x", backend="baidu")


_EMPTY_PAGE = "<html><body><input name='q' value='x'></body></html>"


def test_web_search_empty_result_self_heals(monkeypatch: pytest.MonkeyPatch) -> None:
    """T23c 空结果自愈:降级空窗(200 但零结果)自动重试一次,第二次命中结果。"""
    import time as _time

    pages = [_EMPTY_PAGE.encode("utf-8"), _DDG_HTML.encode("utf-8")]
    calls: list[Any] = []

    def fake_urlopen(request: Any, timeout: float = 0.0) -> _FakeResponse:
        calls.append(request)
        return _FakeResponse(pages[len(calls) - 1])

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s))  # 重试间隔不真等
    payload = web_search_payload(query="x", backend="duckduckgo")
    assert len(calls) == 2  # 空结果触发一次自愈重试
    assert payload["count"] == 2
    assert "note" not in payload


def test_web_search_persistent_empty_carries_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """T23c:自愈重试后仍空 → note 引导模型换措辞,而非让空窗被误读成无结果。"""
    import time as _time

    calls: list[Any] = []

    def fake_urlopen(request: Any, timeout: float = 0.0) -> _FakeResponse:
        calls.append(request)
        return _FakeResponse(_EMPTY_PAGE.encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(_time, "sleep", lambda s: None)
    payload = web_search_payload(query="x", backend="duckduckgo")
    assert len(calls) == 2
    assert payload["count"] == 0
    assert "降级" in payload["note"]


def test_probe_failure_fails_fast_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """T23 快速失败:connect 探测连不上 → ValueError(永久故障),urlopen 零调用。

    被墙端点的故障形态就是 connect 挂起——错误文本带「请勿重试」指引,
    模型不该在 15s x 3 次的重试循环里空转近一分钟。
    """

    def refused(*args: Any, **kwargs: Any) -> None:
        raise OSError("connection timed out")

    monkeypatch.setattr("socket.create_connection", refused)
    calls = _urlopen_raises(monkeypatch, AssertionError("探测失败后不该走到 urlopen"))
    with pytest.raises(ValueError, match="不可达"):
        web_search_payload(query="x")
    assert calls["n"] == 0


async def test_build_web_tools_binds_backend(install_urlopen) -> None:
    """T23 装配绑定:工厂 backend 闭包绑定,模型 schema 不含 backend 字段。"""
    calls = install_urlopen(_DDG_HTML.encode("utf-8"))
    tools = build_web_tools(backend="duckduckgo")
    schema = tools[0].spec.parameters
    assert "backend" not in schema.get("properties", {})  # digest 安全:模型不可见
    result = await tools[0].execute(
        ToolCall(id="c1", name="web_search", arguments='{"query": "x"}')
    )
    assert result.is_error is False
    assert calls[0][0].startswith("https://html.duckduckgo.com/html/")


def test_web_search_respects_max_results_and_validates(install_urlopen) -> None:
    install_urlopen(_DDG_HTML.encode("utf-8"))
    assert web_search_payload(query="x", max_results=1, backend="duckduckgo")["count"] == 1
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
    assert payload["text"].startswith("abcde")
    assert payload["truncated"] is True
    assert payload["start_chars"] == 1 and payload["end_chars"] == 5
    assert payload["total_chars"] > 5
    assert payload["next_start_chars"] == 6  # T24 续读句柄
    assert "start_chars=6" in payload["text"]  # text 投影带显式续读指令


def test_web_fetch_segmented_read_continues(install_urlopen, fake_dns) -> None:
    """T24 分段读闭环:第二段从 next_start_chars 续读,读完后无截断无句柄。"""
    install_urlopen(b"<html><body>abcdefghij klmno</body></html>")
    # 正文 "abcdefghij klmno"(16 字符,含空格);首段 5 字符,续段读到底
    first = web_fetch_payload(url="https://example.com/", max_chars=5)
    assert first["text"].startswith("abcde")
    second = web_fetch_payload(
        url="https://example.com/",
        max_chars=DEFAULT_FETCH_MAX_CHARS,
        start_chars=first["next_start_chars"],
    )
    assert second["start_chars"] == 6 and second["end_chars"] == second["total_chars"]
    assert second["truncated"] is False
    assert second["next_start_chars"] is None
    assert "fghij klmno" in second["text"]


def test_web_fetch_start_chars_validates(install_urlopen, fake_dns) -> None:
    """start_chars 口径与 read_file.start_line 一致:从 1 起,非法显式报错。"""
    install_urlopen(_PAGE.encode("utf-8"))
    with pytest.raises(ValueError, match="start_chars"):
        web_fetch_payload(url="https://example.com/", start_chars=0)
    # 起始超出文末:返回空窗口不报错,模型据此自行判断(read_file 同款)
    payload = web_fetch_payload(url="https://example.com/", start_chars=10_000)
    assert payload["text"] == "" and payload["truncated"] is False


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


# ---------------------------------------------------------------- ⑪ REST 重试


def _urlopen_raises(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> dict[str, int]:
    """urlopen 替身:每次调用抛预置异常,返回调用计数。"""
    calls = {"n": 0}

    def handler(request: Any, timeout: float = 0.0) -> _FakeResponse:
        calls["n"] += 1
        raise exc

    monkeypatch.setattr("urllib.request.urlopen", handler)
    return calls


def test_transient_network_failure_raises_retry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """网络异常(URLError)是瞬时故障:抛 ToolRetryError,交幂等管道重试。"""
    calls = _urlopen_raises(monkeypatch, urllib.error.URLError("connection reset"))
    with pytest.raises(ToolRetryError, match="瞬时故障"):
        web_search_payload(query="x")
    assert calls["n"] == 1  # payload 层只分类不重试,重试是 core 执行管道的职责


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_retryable_http_status_raises_retry_error(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """5xx / 429 是瞬时故障:值得按 RetryPolicy 退避重来。"""
    _urlopen_raises(
        monkeypatch,
        urllib.error.HTTPError("https://html.duckduckgo.com/html/", status, "err", None, None),
    )
    with pytest.raises(ToolRetryError, match=f"HTTP {status}"):
        web_search_payload(query="x")


def test_permanent_http_status_not_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    """404 等 4xx 是永久故障:折算 ValueError,不浪费重试。"""
    calls = _urlopen_raises(
        monkeypatch,
        urllib.error.HTTPError("https://html.duckduckgo.com/html/", 404, "nope", None, None),
    )
    with pytest.raises(ValueError, match="HTTP 404"):
        web_search_payload(query="x")
    assert calls["n"] == 1


async def test_tool_execute_retries_transient_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端:幂等声明下 core 执行管道真重试——前两次瞬时失败,第三次成功。"""
    attempts = {"n": 0}

    def flaky(request: Any, timeout: float = 0.0) -> _FakeResponse:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise urllib.error.URLError("conn reset")
        return _FakeResponse(_DDG_HTML.encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", flaky)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    # mainspring.tool 属性被包内同名 tool 函数遮蔽,这里要的是模块本体
    core_tool = importlib.import_module("mainspring.tool")
    monkeypatch.setattr(core_tool.asyncio, "sleep", fake_sleep)  # 退避不真等

    tool = build_web_tools(backend="duckduckgo")[0]
    assert tool.spec.idempotent is True
    result = await tool.execute(ToolCall(id="c1", name="web_search", arguments='{"query": "x"}'))
    assert result.is_error is False
    assert attempts["n"] == 3  # RetryPolicy 默认 max_attempts=3
    assert len(sleeps) == 2  # 两次退避间隔
    assert "Example A" in result.content


async def test_permanent_failure_fills_error_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端:永久故障(404)一次即回填 is_error,不触发退避重试。"""
    calls = _urlopen_raises(
        monkeypatch,
        urllib.error.HTTPError("https://html.duckduckgo.com/html/", 404, "nope", None, None),
    )
    tool = build_web_tools()[0]
    result = await tool.execute(ToolCall(id="c1", name="web_search", arguments='{"query": "x"}'))
    assert result.is_error is True
    assert calls["n"] == 1  # 未重试


# --------------------------------------------------------- 结果泛化提示(T23d)

# 真机实案(pg 会话 sess_9e77…原样):模型 query「极氪8X 详细参数 2026」,
# 限定词把引擎排序冲淡,5 条全是泛品牌页,无一条含「8X」字样
_GENERALIZED = [
    {
        "title": "极氪官网",
        "url": "https://www.zeekrlife.com/home",
        "snippet": "ZEEKR 极氪,共创极致体验的出行生活。",
    },
    {
        "title": "极氪 官网",
        "url": "https://www.zeekrlife.com/zeekrx",
        "snippet": "打造出三款划时代产品,ZEEKR 001定位于豪华猎装轿",
    },
    {
        "title": "极氪 (吉利控股集团旗下智能电动品牌)_百度百科",
        "url": "https://baike.baidu.com/item/%E6%9E%81%E6%B0%AA/60147381",
        "snippet": "极氪是浙江吉利控股集团有限公司旗下全球豪华科技品牌",
    },
    {
        "title": "【 极氪 】_ 极氪 汽车价格_ 极氪 报价-汽车之家",
        "url": "https://www.autohome.com.cn/cars/brand-456.html",
        "snippet": "提供2026在售极氪车型的最新报价",
    },
    {
        "title": "【 极氪 7X】 极氪 _ 极氪 7X报价_汽车之家",
        "url": "https://www.autohome.com.cn/7777",
        "snippet": "汽车之家极氪7X频道",
    },
]


def test_relevance_note_flags_generalized_results() -> None:
    """限定词冲淡排序的真机形态:核心词零命中 → note 引导换词重搜 / fetch 核实。"""
    note = _relevance_note("极氪8X 详细参数 2026", _GENERALIZED)
    assert note is not None
    assert "极氪8X" in note
    assert "重搜" in note
    assert "web_fetch" in note


def test_relevance_note_silent_on_hit() -> None:
    """命中即静默:好结果的 title 去空白后含核心词(含空格排版也不误报)。"""
    good = [
        {
            "title": "【 极氪8X 】 极氪 _ 极氪8X 报价_汽车之家",
            "url": "https://www.autohome.com.cn/8148",
            "snippet": "极氪8X报价",
        },
        {"title": "极氪官网", "url": "https://www.zeekrlife.com/home", "snippet": "品牌页"},
    ]
    assert _relevance_note("极氪8x", good) is None  # 大小写不敏感命中第一条


def test_relevance_note_skips_short_core_and_empty() -> None:
    """单字符核心词(「a b」类 query)与空结果不判——没有可锚定的核心词。"""
    fake = [{"title": "x", "url": "u", "snippet": "s"}]
    assert _relevance_note("a b", fake) is None
    assert _relevance_note("极氪8x", []) is None
    assert _relevance_note("极氪8x 详细参数", []) is None


def test_search_payload_carries_note_on_generalized_results(install_urlopen) -> None:
    """payload 集成:结果非空但泛化时 note 进 payload;正常结果不带。"""
    page = (
        '<li class="b_algo"><h2><a href="https://example.com/brand">极氪 官网</a></h2>'
        '<div class="b_caption"><p>品牌介绍页</p></div></li>'
    ).encode()
    install_urlopen(page)
    payload = web_search_payload(query="极氪8X 详细参数 2026")
    assert payload["count"] == 1
    assert "极氪8X" in payload["note"]


def test_core_token_extracts_longest_token() -> None:
    """核心词 = 最长 token;同长取先出现的(模型习惯主题词在前);单 token 不给。"""
    from mainspring_coding_tools.web import _core_token

    assert _core_token("极氪8x 2026 最新信息") == "极氪8x"  # 同长取首,恰为主题词
    assert _core_token("the zeekr 8x") == "zeekr"
    assert _core_token("极氪8x") is None  # 单 token 无缩短空间
    assert _core_token("") is None
    assert _core_token("a b") is None  # 全是单字符


def test_search_self_heals_by_core_word_retry(install_urlopen) -> None:
    """T27b:泛化结果(限定词宽化)→ 程序自动用核心词重搜,命中即换用重搜结果。

    fake 按 URL 的 q 参数分发:原 query 返回泛品牌页,核心词返回精准结果——
    复刻真机「极氪8x 单词命中 / 加后缀必宽化」的 Bing 形态。
    """
    good = (
        '<li class="b_algo"><h2><a href="https://autohome.com.cn/8148">极氪8X 报价</a></h2>'
        '<div class="b_caption"><p>极氪8X参数配置</p></div></li>'
    )
    bad = (
        '<li class="b_algo"><h2><a href="https://example.com/brand">极氪 官网</a></h2>'
        '<div class="b_caption"><p>品牌介绍页</p></div></li>'
    )

    def handler(request: Any, timeout: float = 0.0) -> _FakeResponse:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        q = qs.get("q", [""])[0]
        # 真机形态复刻:单词 query 命中,带后缀的多词 query 被宽化成泛品牌页
        body = good if " " not in q else bad
        return _FakeResponse(body.encode("utf-8"))

    # mainspring_coding_tools.web 模块内的 urlopen 引用
    import mainspring_coding_tools.web as web_module

    original = web_module.urllib.request.urlopen
    web_module.urllib.request.urlopen = handler
    try:
        payload = web_search_payload(query="极氪8x 2026 最新信息")
    finally:
        web_module.urllib.request.urlopen = original
    assert payload["count"] == 1
    assert "8148" in payload["results"][0]["url"]  # 换用了重搜结果
    assert "自动改用核心词" in payload["note"]
    assert "极氪8x" in payload["note"]


def test_search_core_word_retry_still_miss_falls_back_to_note(install_urlopen) -> None:
    """重搜也零命中(真机「领克10」形态:引擎确实没有)→ 退回原提示,不假装命中。"""
    bad = (
        '<li class="b_algo"><h2><a href="https://example.com/brand">领克 官网</a></h2>'
        '<div class="b_caption"><p>品牌介绍页</p></div></li>'
    )

    def handler(request: Any, timeout: float = 0.0) -> _FakeResponse:
        return _FakeResponse(bad.encode("utf-8"))

    import mainspring_coding_tools.web as web_module

    original = web_module.urllib.request.urlopen
    web_module.urllib.request.urlopen = handler
    try:
        payload = web_search_payload(query="领克10 2026 最新信息")
    finally:
        web_module.urllib.request.urlopen = original
    assert payload["count"] == 1
    assert "领克10" in payload["note"]
    assert "自动改用" not in payload["note"]


def test_search_single_token_never_retries(install_urlopen) -> None:
    """单 token query 无缩短空间,零命中只带 note,不发第二次请求。"""
    bad = (
        '<li class="b_algo"><h2><a href="https://example.com/brand">极氪 官网</a></h2>'
        '<div class="b_caption"><p>品牌介绍页</p></div></li>'
    )
    calls = install_urlopen(bad.encode("utf-8"))
    payload = web_search_payload(query="极氪8x")
    assert payload["count"] == 1
    assert "极氪8x" in payload["note"]
    assert len(calls) == 1  # 只有原始请求
