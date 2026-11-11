"""web 工具包(T15-⑥):web_search / web_fetch,urllib stdlib 零第三方依赖。

通用智能体的「出网」通道:搜索公网网页、抓取正文转纯文本。设计不变量:

- **零第三方依赖**:urllib.request + html.parser,与 sandbox 外挂同一纪律;
  不给 coding-tools 加 requests / httpx / bs4——搜索端点(DuckDuckGo HTML 版)
  与 HTML→文本转换都是正则 + 标准库解析器能稳定覆盖的形态,DDG 改版时只改
  本文件的解析函数,不牵动依赖树。
- **SSRF 防线内置**:工具跑在宿主进程(非沙箱 worker),放任模型指 URL 等于把
  loopback / 内网(云元数据服务)交给模型。scheme 限 http/https,抓取前解析
  主机名,任一 IP 落在 private / loopback / link-local / reserved / multicast
  即拒绝;``allow_private`` 不开参数口——需要内网抓取的宿主应自写工具,不给
  模型留开内网的默认口子。DNS 重绑定只做首查(抓取前解析一次),完全防重绑定
  需要出网代理,属 v2。
- **输出结构化**:与文件工具同口径走 ``base_payload``;搜索结果剥成
  title / url / snippet,fetch 剥 script/style 后的纯文本带 truncated 标志,
  超大响应(>4MB)硬顶截断。
- 错误路径分两类(⑪ REST 重试):瞬时故障(网络异常 / 超时 / 5xx / 429)抛
  ``ToolRetryError``——两工具是只读 GET,声明 ``idempotent=True`` 后由 core 工具
  执行管道按 RetryPolicy 指数退避重试(默认 3 次);永久故障(4xx、SSRF 拒绝、
  参数非法)仍抛 ValueError,由 core 收口成 ``is_error=True`` 的 ToolResult,
  不向 run 抛异常,也不浪费重试。

用法示例::

    from mainspring_coding_tools.web import build_web_tools

    agent = Agent(..., tools=[*build_web_tools()])
"""

from __future__ import annotations

import html
import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

from mainspring.errors import ToolRetryError
from mainspring.tool import Tool, tool

from .payload import base_payload

__all__ = [
    "DEFAULT_FETCH_MAX_CHARS",
    "DEFAULT_SEARCH_RESULTS",
    "build_web_tools",
    "web_fetch_payload",
    "web_search_payload",
]

DEFAULT_SEARCH_RESULTS = 6
DEFAULT_FETCH_MAX_CHARS = 20_000
_FETCH_TIMEOUT_S = 15.0
_FETCH_MAX_BYTES = 4 * 1024 * 1024  # 响应体硬顶:防超大响应吃满内存
_USER_AGENT = "mainspring-agent/0.1 (web-tools)"

# 瞬时 HTTP 状态(⑪):值得按 RetryPolicy 退避重试;其余 4xx 是永久故障,不重试
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# DuckDuckGo HTML 版端点:无 key、返回稳定的服务端渲染结果页(⑥ 选型依据)
_SEARCH_ENDPOINT = "https://html.duckduckgo.com/html/"

# 块级标签 → 换行;剥离区 → 内容整个丢弃
_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "tr",
        "ul",
        "ol",
        "table",
        "section",
        "article",
        "header",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }
)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "head"})


class _TextExtractor(HTMLParser):
    """HTML → 纯文本:剥 script/style,块级标签换行,convert_charrefs 解实体。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._chunks: list[str] = []
        self.title = ""

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        if tag in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data.strip()
        elif self._skip_depth == 0:
            self._chunks.append(data)

    def text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _assert_public_http(url: str) -> None:
    """SSRF 防线:scheme 限 http/https,主机解析出的所有 IP 必须公网(见模块 docstring)。"""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"仅支持 http/https URL,收到:{url!r}")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"URL 缺少主机名:{url!r}")
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(f"主机名解析失败:{hostname}") from exc
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
        ):
            raise ValueError(f"拒绝访问非公网地址:{hostname} → {address}")


def _strip_tags(fragment: str) -> str:
    """标题 / 摘要里的内联标签与实体剥成纯文本,压成单行。"""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    return re.sub(r"\s+", " ", plain).strip()


def _result_url(href: str) -> str:
    """DDG 结果链接还原:重定向包装(/l/?uddg=<encoded>)剥出真实 URL。"""
    url = html.unescape(href)
    if url.startswith("//"):
        url = f"https:{url}"
    parsed = urllib.parse.urlsplit(url)
    if parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg", [url])
        url = target[0]
    return url


_RESULT_RE = re.compile(
    r'class="result__a"[^>]*href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>', re.DOTALL
)
_SNIPPET_RE = re.compile(r'class="result__snippet"[^>]*>(?P<snippet>.*?)</a>', re.DOTALL)


def _parse_ddg(page: str) -> list[dict[str, str]]:
    """DDG HTML 结果页 → 结构化列表;端点改版时只改这里(与请求解耦,便于 mock)。"""
    anchors = [
        (match.group("href"), _strip_tags(match.group("title")))
        for match in _RESULT_RE.finditer(page)
    ]
    snippets = [_strip_tags(match.group("snippet")) for match in _SNIPPET_RE.finditer(page)]
    results: list[dict[str, str]] = []
    for index, (href, title) in enumerate(anchors):
        if not title:
            continue
        results.append(
            {
                "title": title,
                "url": _result_url(href),
                "snippet": snippets[index] if index < len(snippets) else "",
            }
        )
    return results


def web_search_payload(*, query: str, max_results: int = DEFAULT_SEARCH_RESULTS) -> dict[str, Any]:
    """web_search 的纯逻辑:查询 DDG HTML 端点,产出结构化结果(便于直接做快照测试)。"""
    if max_results < 1:
        raise ValueError(f"max_results 必须为正,收到 {max_results}")
    request = urllib.request.Request(
        _SEARCH_ENDPOINT,
        data=urllib.parse.urlencode({"q": query}).encode("utf-8"),
        headers={"User-Agent": _USER_AGENT},
    )
    page = _urlopen_text(request)
    results = _parse_ddg(page)[:max_results]
    return base_payload("web_search", query=query, count=len(results), results=results)


def web_fetch_payload(*, url: str, max_chars: int = DEFAULT_FETCH_MAX_CHARS) -> dict[str, Any]:
    """web_fetch 的纯逻辑:抓取公网网页,剥 script/style 输出纯文本正文。"""
    if max_chars < 1:
        raise ValueError(f"max_chars 必须为正,收到 {max_chars}")
    _assert_public_http(url)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
        },
    )
    final_url, content_type, page = _urlopen_full(request)
    extractor = _TextExtractor()
    extractor.feed(page)
    extractor.close()
    text = extractor.text()
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    return base_payload(
        "web_fetch",
        url=url,
        final_url=final_url,
        content_type=content_type,
        title=extractor.title,
        truncated=truncated,
        text=text,
    )


def _request_failure(exc: Exception) -> Exception:
    """网络异常分类(⑪):瞬时故障抛 ToolRetryError,永久故障折算 ValueError。

    HTTPError 是 URLError 子类,必须先捕:5xx / 429 是瞬时的值得重来,4xx
    (403 / 404 …)重试也不会好,归 ValueError。网络层异常(URLError 包着的
    socket 错误 / 超时 / 连接中断)统一视为瞬时——DNS 硬失败多试两次也无害,
    不做更细的错误形状猜测,重试资格只按这层显式分类。
    """
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in _RETRYABLE_STATUS:
            raise ToolRetryError(f"HTTP {exc.code},瞬时故障,值得重试") from exc
        raise ValueError(f"请求失败:HTTP {exc.code}") from exc
    raise ToolRetryError(f"请求失败(瞬时故障):{exc}") from exc


def _urlopen_text(request: urllib.request.Request) -> str:
    """发请求读响应体(文本);异常按瞬时 / 永久分类后交工具管道处置。"""
    try:
        with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_S) as response:
            body = response.read(_FETCH_MAX_BYTES)  # urllib 无类型桩,read 返回 Any
            text: str = body.decode("utf-8", errors="replace")
            return text
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        ConnectionError,
        OSError,
    ) as exc:
        _request_failure(exc)
        raise  # 不可达:_request_failure 必抛,类型检查器安抚


def _urlopen_full(request: urllib.request.Request) -> tuple[str, str, str]:
    """发请求读响应(带最终 URL 与 Content-Type);异常口径同 _urlopen_text。"""
    try:
        with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT_S) as response:
            headers = response.headers
            raw = response.read(_FETCH_MAX_BYTES)
            final_url = response.geturl()
            content_type = headers.get("Content-Type", "")
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        ConnectionError,
        OSError,
    ) as exc:
        _request_failure(exc)
        raise  # 不可达:_request_failure 必抛,类型检查器安抚
    charset = "utf-8"
    match = re.search(r"charset=([\w-]+)", content_type)
    if match:
        charset = match.group(1)
    return final_url, content_type, raw.decode(charset, errors="replace")


def build_web_tools() -> list[Tool]:
    """web 工具(T15-⑥):web_search / web_fetch。工厂内闭包 + 显式注解还原
    (与 files.py 同款解法:``from __future__ import annotations`` 下闭包拿到
    的是字符串注解,@tool 生成不了 schema)。"""

    def web_search(query: str, max_results: int = DEFAULT_SEARCH_RESULTS) -> dict[str, Any]:
        """搜索公网网页,返回 title / url / snippet 列表。"""
        return web_search_payload(query=query, max_results=max_results)

    def web_fetch(url: str, max_chars: int = DEFAULT_FETCH_MAX_CHARS) -> dict[str, Any]:
        """抓取公网网页正文(纯文本,已剥 script/style),超长按 max_chars 截断。"""
        return web_fetch_payload(url=url, max_chars=max_chars)

    web_search.__annotations__ = {
        "query": str,
        "max_results": int,
        "return": dict[str, Any],
    }
    web_fetch.__annotations__ = {
        "url": str,
        "max_chars": int,
        "return": dict[str, Any],
    }
    return [
        tool(
            web_search,
            name="web_search",
            description=(
                "搜索公网网页(DuckDuckGo),返回标题 / 链接 / 摘要列表;"
                "先搜后取:用 web_fetch 抓取感兴趣的结果页正文。"
            ),
            strict=True,
            timeout=30.0,
            idempotent=True,  # 只读 GET:瞬时故障按 RetryPolicy 退避重试(⑪)
        ),
        tool(
            web_fetch,
            name="web_fetch",
            description=(
                "抓取公网 http(s) 网页并转成纯文本(自动剥 script/style),"
                "返回标题、正文与截断标志;内网 / 回环地址一律拒绝。"
            ),
            strict=True,
            timeout=30.0,
            idempotent=True,  # 只读 GET:瞬时故障按 RetryPolicy 退避重试(⑪)
        ),
    ]
