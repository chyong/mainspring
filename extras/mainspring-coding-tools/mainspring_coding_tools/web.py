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
- **快速失败(T23)**:被墙 / 不可达端点的故障形态是 connect 阶段挂起(实测
  DDG 在大陆网络 10s 内无响应)——urlopen 之前先做 TCP 连通探测(5s 上限,
  逐解析地址尝试),连不上直接判永久故障回填「请勿重试」的行动指引,不让
  模型在 15s x 3 次的重试循环里干等近一分钟。读超时 / 5xx 仍是瞬时故障照旧重试。
- **搜索后端可配置(T23)**:端点与解析函数成对注册(``_SEARCH_BACKENDS`` /
  ``_SEARCH_PARSERS``),yaml ``agent.web.search_backend`` 选型;默认 bing
  (大陆直连可达),海外部署可切回 duckduckgo。换引擎只动本文件,不牵动依赖树。

用法示例::

    from mainspring_coding_tools.web import build_web_tools

    agent = Agent(..., tools=[*build_web_tools()])          # 默认 bing
    agent = Agent(..., tools=[*build_web_tools("duckduckgo")])
"""

from __future__ import annotations

import base64
import html
import ipaddress
import re
import socket
import time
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
    "DEFAULT_SEARCH_BACKEND",
    "DEFAULT_SEARCH_RESULTS",
    "build_web_tools",
    "web_fetch_payload",
    "web_search_payload",
]

DEFAULT_SEARCH_RESULTS = 6
DEFAULT_FETCH_MAX_CHARS = 20_000
DEFAULT_SEARCH_BACKEND = "bing"
_FETCH_TIMEOUT_S = 15.0
_FETCH_MAX_BYTES = 4 * 1024 * 1024  # 响应体硬顶:防超大响应吃满内存
_CONNECT_TIMEOUT_S = 5.0  # TCP 连通探测上限(T23):被墙端点 connect 挂起,5s 判死快速失败
_USER_AGENT = "mainspring-agent/0.1 (web-tools)"

# 瞬时 HTTP 状态(⑪):值得按 RetryPolicy 退避重试;其余 4xx 是永久故障,不重试
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

# 搜索后端注册表(T23):端点与解析函数成对声明;默认 bing(大陆直连可达,
# DDG 被墙时 web_search 100% 失败)。换引擎 = 加一对注册项,不动请求与装配。
_SEARCH_BACKENDS: dict[str, str] = {
    "bing": "https://www.bing.com/search",
    "duckduckgo": "https://html.duckduckgo.com/html/",
}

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
    """SSRF 防线 + 连通探测:scheme 限 http/https,解析出的所有 IP 必须公网,
    再做 TCP 连通探测(见模块 docstring 快速失败一节)。"""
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
    addresses: list[str] = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        addresses.append(str(address))
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
        ):
            raise ValueError(f"拒绝访问非公网地址:{hostname} → {address}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    _probe_connect(hostname, port, addresses)


def _probe_connect(hostname: str, port: int, addresses: list[str]) -> None:
    """TCP 连通探测(T23 快速失败):urlopen 之前先连一次,逐解析地址尝试。

    被墙 / 不可达端点的故障形态是 connect 阶段挂起(DNS 污染返回假 IP 后
    TCP 无响应),读超时重试救不了——5s 内任一地址连不上即判永久故障,错误
    文本带「请勿重试」的行动指引,让模型直接告知用户而不是空转重试循环。
    连接成功即关闭(探测不作传输),真实请求仍由 urlopen 自己建连。
    """
    for target in addresses:
        try:
            with socket.create_connection((target, port), timeout=_CONNECT_TIMEOUT_S):
                return
        except OSError:
            continue
    raise ValueError(
        f"端点连接不可达({hostname}:{port},connect 在 {_CONNECT_TIMEOUT_S}s 内未成功,"
        "可能被墙或网络受限):属永久故障,请勿重试本工具,直接向用户说明无法联网访问"
    )


def _strip_tags(fragment: str) -> str:
    """标题 / 摘要里的内联标签与实体剥成纯文本,压成单行。"""
    plain = html.unescape(re.sub(r"<[^>]+>", " ", fragment))
    return re.sub(r"\s+", " ", plain).strip()


def _result_url(href: str) -> str:
    """结果链接还原:DDG(/l/?uddg=)与 Bing(/ck/a?u=a1<base64>)重定向包装剥出真实 URL。"""
    url = html.unescape(href)
    if url.startswith("//"):
        url = f"https:{url}"
    parsed = urllib.parse.urlsplit(url)
    if parsed.path.startswith("/l/"):
        target = urllib.parse.parse_qs(parsed.query).get("uddg", [url])
        return target[0]
    if parsed.path.startswith("/ck/a"):
        # Bing 国际版(ensearch=1)结果链接:u=a1<urlsafe_b64,无 padding>。真实
        # URL 编码在 u 参数里,解码失败兜底返回原 href(降级为可点击的重定向链)
        wrapped = urllib.parse.parse_qs(parsed.query).get("u", [None])[0]
        if wrapped and wrapped.startswith("a1"):
            try:
                raw = wrapped[2:]
                return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                pass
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


# Bing 结果块:主结果区 li.b_algo 内,h2>a 是标题链接(含 <strong> 分词),摘要
# 在 b_caption>p。先切块再解析——页面其他区域的 h2>a(侧栏推荐)不混入。
_BING_RESULT_RE = re.compile(
    r'<h2[^>]*><a[^>]+href="(?P<href>[^"]+)"[^>]*>(?P<title>.*?)</a>', re.DOTALL
)
_BING_SNIPPET_RE = re.compile(r'class="b_caption"[^>]*>\s*<p[^>]*>(?P<snippet>.*?)</p>', re.DOTALL)
_BING_BLOCK_RE = re.compile(r'<li class="b_algo".*?</li>', re.DOTALL)


def _parse_bing(page: str) -> list[dict[str, str]]:
    """Bing HTML 结果页 → 结构化列表;端点改版时只改这里(与请求解耦,便于 mock)。"""
    results: list[dict[str, str]] = []
    for block in _BING_BLOCK_RE.finditer(page):
        anchor = _BING_RESULT_RE.search(block.group(0))
        if anchor is None:
            continue
        title = _strip_tags(anchor.group("title"))
        if not title:
            continue
        snippet = _BING_SNIPPET_RE.search(block.group(0))
        results.append(
            {
                "title": title,
                "url": _result_url(anchor.group("href")),
                "snippet": _strip_tags(snippet.group("snippet")) if snippet else "",
            }
        )
    return results


_SEARCH_PARSERS: dict[str, Any] = {
    "bing": _parse_bing,
    "duckduckgo": _parse_ddg,
}


def _core_token(query: str) -> str | None:
    """query 的核心词:最长 token;单 token 或过短(无缩短空间)时返回 None。

    模型习惯把主题词放开头,同长并列时取先出现的(「极氪8x 2026 最新信息」
    三段同长,取首段正是主题词)。核心词是原 query 的子集——用它重搜不引入
    新意图,语义安全。
    """
    tokens = query.split()
    if len(tokens) < 2:
        return None
    core = max(tokens, key=len)
    return core if len(core) >= 2 else None


def _relevance_note(query: str, results: list[dict[str, str]]) -> str | None:
    """结果与 query 核心词零命中时的泛化提示(T23d)。

    真机实案:模型把 query 写成「极氪8X 详细参数 2026」,限定词把引擎排序冲淡,
    返回的全是泛品牌页(无一条含「8X」字样),模型只看 snippet 就下结论「平台
    未收录」——目标信息明明在结果之外的车型页里。判定:query 按空白切分取最长
    token 为核心词(去空白、忽略大小写)对 title / snippet / url 做子串匹配,
    全部零命中即附行动指引。命中判定从宽(子串即可),宁可漏报不误报:漏报维持
    现状,误报会在正常结果上叠噪音;单字符 token 不判(「a b」类 query 无核心词
    可言)。
    """
    tokens = query.split()
    if not results or not tokens:
        return None
    core = max(tokens, key=len)
    if len(core) < 2:
        return None
    needle = re.sub(r"\s+", "", core).lower()
    for item in results:
        haystack = re.sub(
            r"\s+", "", f"{item.get('title', '')} {item.get('snippet', '')} {item.get('url', '')}"
        ).lower()
        if needle in haystack:
            return None
    return (
        f"以上结果均未直接命中查询核心词「{core}」——常见原因是限定词过多把检索"
        "泛化(返回的是更宽泛或相近的主题页),不代表目标信息不存在;建议缩短查询"
        f"只保留核心词「{core}」重搜一次,或对疑似相关条目用 web_fetch 抓正文核实,"
        "不要凭本列表直接下「查不到」的结论"
    )


def web_search_payload(
    *,
    query: str,
    max_results: int = DEFAULT_SEARCH_RESULTS,
    backend: str = DEFAULT_SEARCH_BACKEND,
) -> dict[str, Any]:
    """web_search 的纯逻辑:查询选定后端的 HTML 端点,产出结构化结果(便于直接做快照测试)。

    backend(T23):bing(默认,大陆直连可达)/ duckduckgo;请求形态随端点差异
    分支(DDG 用 POST 表单,Bing 用 GET query),解析函数按注册表分派。
    空结果自愈(T23c):无 cookie 请求偶发命中引擎降级窗口——返回 200 但零结果,
    稍后重试即恢复(实测 0→5 条)。payload 层对空结果自愈重试一次,仍空则带
    note 降级提示引导模型换措辞,不让模型把「降级空窗」误读成「真的没有结果」。
    结果泛化自愈(T27b):结果非空但均未命中查询核心词(限定词过多把排序冲淡的
    典型形态,实测「极氪8x」单词命中、加任意后缀必宽化成品牌页)时,**程序层
    自动用核心词重搜一次**——T27 的 note 只是建议,真机复测弱模型收到仍不重试
    照旧下结论,自愈不能赌模型自觉;核心词是原 query 子集,重搜不引入新意图。
    重搜命中则换用重搜结果并注明,仍零命中才退回 note 引导。
    """
    if max_results < 1:
        raise ValueError(f"max_results 必须为正,收到 {max_results}")
    endpoint = _SEARCH_BACKENDS.get(backend)
    if endpoint is None:
        raise ValueError(f"未知搜索后端:{backend!r};可选:{', '.join(_SEARCH_BACKENDS)}")
    _assert_public_http(endpoint)  # 校验 + 连通探测:被墙端点在此快速失败,不进重试
    request = _search_request(backend, endpoint, query)
    page = _urlopen_text(request)
    results = _SEARCH_PARSERS[backend](page)[:max_results]
    note: str | None = None
    if not results:
        # 无 cookie 请求偶发命中引擎降级窗口(同 query 稍后重试即恢复,实测 0→5 条):
        # 空「成功响应」RetryPolicy 不管(非异常),payload 层自愈一次,仍空带降级提示
        time.sleep(1.5)
        page = _urlopen_text(_search_request(backend, endpoint, query))
        results = _SEARCH_PARSERS[backend](page)[:max_results]
        if not results:
            note = (
                "本次搜索返回 0 条结果,可能是引擎临时降级;可换更具体的措辞重试一次,"
                "或直接告知用户当前搜索不可用,不要原地反复空搜"
            )
    if note is None and results:
        miss_note = _relevance_note(query, results)
        core = _core_token(query)
        if miss_note is not None and core is not None:
            retry = _SEARCH_PARSERS[backend](
                _urlopen_text(_search_request(backend, endpoint, core))
            )[:max_results]
            if retry and _relevance_note(core, retry) is None:
                results = retry
                note = (
                    f"原始查询「{query}」的结果被引擎宽化(均为相近主题页),"
                    f"已自动改用核心词「{core}」重搜,以下为重搜结果"
                )
            else:
                note = miss_note
        else:
            note = miss_note
    payload = base_payload("web_search", query=query, count=len(results), results=results)
    if note:
        payload["note"] = note
    return payload


def _search_request(backend: str, endpoint: str, query: str) -> urllib.request.Request:
    """构造搜索请求:DDG 用 POST 表单,Bing 用 GET query(ensearch=1 规避降级)。"""
    if backend == "duckduckgo":
        return urllib.request.Request(
            endpoint,
            data=urllib.parse.urlencode({"q": query}).encode("utf-8"),
            headers={"User-Agent": _USER_AGENT},
        )
    return urllib.request.Request(
        f"{endpoint}?{urllib.parse.urlencode({'q': query, 'count': '10', 'ensearch': '1'})}",
        headers={"User-Agent": _USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
    )


def web_fetch_payload(
    *,
    url: str,
    max_chars: int = DEFAULT_FETCH_MAX_CHARS,
    start_chars: int = 1,
) -> dict[str, Any]:
    """web_fetch 的纯逻辑:抓取公网网页,剥 script/style 输出纯文本正文。

    分段读(T24,与 read_file 闭环对齐):超长文章按字符分窗,截断时带
    ``next_start_chars`` 续读句柄,text 末尾追加显式续读指令——模型不必自己
    推算下一段从哪开始,也不会把「只读了前一半」当成全文下结论。参数用
    ``start_chars=1`` 起始(首字符是 1)而非 0,与 read_file 的 start_line 口径一致。
    """
    if max_chars < 1:
        raise ValueError(f"max_chars 必须为正,收到 {max_chars}")
    if start_chars < 1:
        raise ValueError(
            f"start_chars 必须从 1 开始(首字符是 1;要从头读就传 start_chars=1),收到 {start_chars}"
        )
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
    full_text = extractor.text()
    total = len(full_text)
    start = start_chars
    window = full_text[start - 1 : start - 1 + max_chars]
    end = start + len(window) - 1  # 闭区间:本段最后一个字符的序号
    truncated = end < total  # 还有剩余未读
    next_start_chars = end + 1 if truncated else None
    if next_start_chars is not None:
        remaining = total - end
        window += (
            f"\n[本段只读到第 {end} 字符,共 {total} 字符,还有 {remaining} 字符未读。"
            f'必须继续调用 web_fetch(url="{url}", start_chars={next_start_chars}) '
            f"读完剩余内容;全文读完之前不要下结论。]"
        )
    return base_payload(
        "web_fetch",
        url=url,
        final_url=final_url,
        content_type=content_type,
        title=extractor.title,
        start_chars=start,
        end_chars=end,
        total_chars=total,
        truncated=truncated,
        next_start_chars=next_start_chars,
        text=window,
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


def build_web_tools(backend: str = DEFAULT_SEARCH_BACKEND) -> list[Tool]:
    """web 工具(T15-⑥):web_search / web_fetch。工厂内闭包 + 显式注解还原
    (与 files.py 同款解法:``from __future__ import annotations`` 下闭包拿到
    的是字符串注解,@tool 生成不了 schema)。

    ``backend``(T23):搜索后端由宿主装配决定,闭包绑定后不进模型可见的
    参数 schema——schema 变动会牵动 core 的 tools_digest 回放指纹。
    """

    def web_search(query: str, max_results: int = DEFAULT_SEARCH_RESULTS) -> dict[str, Any]:
        """搜索公网网页,返回 title / url / snippet 列表。"""
        return web_search_payload(query=query, max_results=max_results, backend=backend)

    def web_fetch(
        url: str, max_chars: int = DEFAULT_FETCH_MAX_CHARS, start_chars: int = 1
    ) -> dict[str, Any]:
        """抓取公网网页正文(纯文本,已剥 script/style);长文按 start_chars 分段读。"""
        return web_fetch_payload(url=url, max_chars=max_chars, start_chars=start_chars)

    web_search.__annotations__ = {
        "query": str,
        "max_results": int,
        "return": dict[str, Any],
    }
    web_fetch.__annotations__ = {
        "url": str,
        "max_chars": int,
        "start_chars": int,
        "return": dict[str, Any],
    }
    return [
        tool(
            web_search,
            name="web_search",
            description=(
                "搜索公网网页(Bing),返回标题 / 链接 / 摘要列表;"
                "snippet 只是内容预览,价格 / 参数 / 日期等具体数据必须用"
                " web_fetch 抓正文核实。结果与查询明显无关时多为引擎查询纠错,"
                "换更具体的措辞重试一次,仍不相关就换途经,不要反复空搜。"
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
                "长文会按 max_chars 分段:截断时带 next_start_chars,按提示用"
                " start_chars 续读,全文读完之前不要下结论。"
                "注意:部分站点(电商 / 车型报价等)正文由 JS 动态渲染,纯抓取只能"
                "拿到导航骨架——正文里没有目标数据时,换信息源交叉验证"
                "(官方新闻稿 / 百科 / 媒体报道多为服务端渲染),不要凭单一页面"
                "下「没有」的结论。"
            ),
            strict=True,
            timeout=30.0,
            idempotent=True,  # 只读 GET:瞬时故障按 RetryPolicy 退避重试(⑪)
        ),
    ]
