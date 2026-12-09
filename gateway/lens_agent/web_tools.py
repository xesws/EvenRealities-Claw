"""联网搜索与网页正文读取工具（多后端免 Key 级联 + 严格 SSRF 防护）。"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from .tools import Capability, Tool, _t

_USER_AGENT = "EvenRealities-LensAgent/0.1 (+https://github.com/evenrealities)"
_MAX_FETCH_BYTES = 512 * 1024
_MAX_REDIRECTS = 3
_MAX_SEARCH_CHARS = 4_000
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # RFC 6598 / Tailscale 内网段
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_NL_RE = re.compile(r"\n{3,}")

_HTTP: aiohttp.ClientSession | None = None


def _http() -> aiohttp.ClientSession:
    global _HTTP
    if _HTTP is None or _HTTP.closed:
        _HTTP = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=4.2),
            headers={"User-Agent": _USER_AGENT},
        )
    return _HTTP


async def close_http() -> None:
    global _HTTP
    if _HTTP is not None and not _HTTP.closed:
        await _HTTP.close()
    _HTTP = None


# ---------------------------------------------------------------- SSRF 防护


def _is_blocked_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(raw_ip)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return False


async def _resolve_host_ips(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _fam, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    return ips


async def validate_public_url(url: str) -> str:
    """只放行公网 http/https URL，阻断本机、局域网、Tailscale、云元数据等 SSRF 目标。"""
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise PermissionError(f"Unsupported URL scheme: {parsed.scheme or '(none)'}")
    host = (parsed.hostname or "").strip().casefold()
    if not host:
        raise PermissionError("URL is missing a hostname")
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".local", ".internal", ".ts.net", ".home.arpa")
    ):
        raise PermissionError(f"Blocked internal hostname: {host}")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        ips = await _resolve_host_ips(host, port)
    except OSError as exc:
        raise ValueError(f"DNS lookup failed for {host}: {exc}") from exc
    if not ips:
        raise ValueError(f"DNS returned no addresses for {host}")
    for ip in ips:
        if _is_blocked_ip(ip):
            raise PermissionError(f"Blocked non-public IP address ({ip}) for {host}")
    return cleaned


# ---------------------------------------------------------------- HTML 提取


class _HtmlTextExtractor(HTMLParser):
    _SKIP = frozenset({"script", "style", "noscript", "svg", "template"})
    _BLOCK = frozenset({"p", "div", "section", "article", "li", "h1", "h2", "h3", "h4", "br", "tr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.body_parts: list[str] = []

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        t = tag.casefold()
        if t in self._SKIP:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif self._skip_depth == 0 and t in self._BLOCK:
            self.body_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.casefold()
        if t in self._SKIP and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif self._skip_depth == 0 and t in self._BLOCK:
            self.body_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.body_parts.append(data)


def extract_readable_text(html: str) -> tuple[str, str]:
    parser = _HtmlTextExtractor()
    parser.feed(html)
    title = _WS_RE.sub(" ", "".join(parser.title_parts)).strip()
    raw_lines = [
        _WS_RE.sub(" ", line).strip()
        for line in "".join(parser.body_parts).splitlines()
    ]
    body = _NL_RE.sub("\n\n", "\n".join(line for line in raw_lines if line)).strip()
    return title, body


# ---------------------------------------------------------------- web_search


def _format_results(source: str, rows: list[dict[str, str]]) -> str:
    lines = [f"Search results ({source}):"]
    for i, row in enumerate(rows, 1):
        title = _WS_RE.sub(" ", (row.get("title") or "").strip())
        snippet = _WS_RE.sub(" ", (row.get("snippet") or "").strip())[:260]
        url = (row.get("url") or "").strip()
        entry = f"{i}. {title}"
        if snippet:
            entry += f" — {snippet}"
        if url:
            entry += f"\n   {url}"
        lines.append(entry)
    text = "\n".join(lines)
    if len(text) > _MAX_SEARCH_CHARS:
        text = text[:_MAX_SEARCH_CHARS] + "\n... (truncated)"
    return text


async def _search_tavily(query: str, limit: int, api_key: str) -> list[dict[str, str]]:
    http = _http()
    async with http.post(
        "https://api.tavily.com/search",
        json={"api_key": api_key, "query": query, "max_results": limit, "search_depth": "basic"},
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Tavily HTTP {resp.status}")
        data = await resp.json()
    return [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "snippet": str(item.get("content") or ""),
        }
        for item in (data.get("results") or [])[:limit]
    ]


async def _search_brave(query: str, limit: int, api_key: str) -> list[dict[str, str]]:
    http = _http()
    async with http.get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": limit},
        headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Brave HTTP {resp.status}")
        data = await resp.json()
    web_rows = ((data.get("web") or {}).get("results") or [])[:limit]
    return [
        {
            "title": str(item.get("title") or ""),
            "url": str(item.get("url") or ""),
            "snippet": str(item.get("description") or ""),
        }
        for item in web_rows
    ]


def _search_ddgs_sync(query: str, limit: int) -> list[dict[str, str]]:
    from ddgs import DDGS

    out: list[dict[str, str]] = []
    with DDGS(timeout=3) as ddgs:
        for item in ddgs.text(query, max_results=limit) or []:
            out.append(
                {
                    "title": str(item.get("title") or ""),
                    "url": str(item.get("href") or item.get("url") or ""),
                    "snippet": str(item.get("body") or item.get("snippet") or ""),
                }
            )
    return out


async def _search_wikipedia(query: str, limit: int) -> list[dict[str, str]]:
    lang = "zh" if _CJK_RE.search(query) else "en"
    http = _http()
    async with http.get(
        f"https://{lang}.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "list": "search",
            "format": "json",
            "utf8": "1",
            "srlimit": str(limit),
            "srsearch": query,
        },
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Wikipedia HTTP {resp.status}")
        data = await resp.json()
    hits = ((data.get("query") or {}).get("search") or [])[:limit]
    rows: list[dict[str, str]] = []
    for item in hits:
        title = str(item.get("title") or "")
        snippet = _TAG_RE.sub("", str(item.get("snippet") or ""))
        rows.append(
            {
                "title": title,
                "url": f"https://{lang}.wikipedia.org/wiki/{title.replace(' ', '_')}",
                "snippet": snippet,
            }
        )
    return rows


async def _web_search(args: dict) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        return _t("请提供搜索词 query。", "Provide a search query.")
    limit = max(1, min(int(args.get("max_results") or 5), 8))

    tavily_key = os.environ.get("TAVILY_API_KEY", "").strip()
    if tavily_key:
        try:
            rows = await _search_tavily(query, limit, tavily_key)
            if rows:
                return _format_results("tavily", rows)
        except Exception:
            pass

    brave_key = os.environ.get("BRAVE_API_KEY", "").strip()
    if brave_key:
        try:
            rows = await _search_brave(query, limit, brave_key)
            if rows:
                return _format_results("brave", rows)
        except Exception:
            pass

    try:
        rows = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _search_ddgs_sync, query, limit),
            timeout=3.6,
        )
        if rows:
            return _format_results("web", rows)
    except Exception:
        pass

    try:
        rows = await _search_wikipedia(query, limit)
        if rows:
            return _format_results("wikipedia", rows)
    except Exception:
        pass

    return _t(
        f"暂时未能检索到 {query!r} 的实时结果，请如实告知用户不要编造。",
        f"Could not fetch live search results for {query!r}; tell the user honestly and do not guess.",
    )


WEB_SEARCH = Tool(
    name="web_search",
    description=_t(
        "联网搜索实时信息、新闻、文档、版本发布、比分、股价等。需要最新事实或不确定的外部知识时用它。",
        "Search the live web for news, documentation, latest releases, scores, prices, "
        "or current facts you are not certain about.",
    ),
    capability=Capability.READ,
    budget_ms=5000,
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Concise search query."},
            "max_results": {"type": "integer", "description": "Number of results (default 5, max 8)."},
        },
        "required": ["query"],
    },
    handler=_web_search,
    label=_t("搜网页", "Search"),
)


# ---------------------------------------------------------------- web_fetch


async def _web_fetch(args: dict) -> str:
    raw_url = str(args.get("url") or "").strip()
    max_chars = max(500, min(int(args.get("max_chars") or 4000), 8000))
    current = await validate_public_url(raw_url)
    http = _http()

    for _ in range(_MAX_REDIRECTS + 1):
        async with http.get(current, allow_redirects=False) as resp:
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location")
                if not loc:
                    return _t(f"网页返回重定向但缺少 Location：{current}", f"Redirect missing Location for {current}")
                current = await validate_public_url(urljoin(current, loc))
                continue
            if resp.status >= 400:
                return _t(f"打开网页失败（HTTP {resp.status}）：{current}", f"Fetch failed (HTTP {resp.status}): {current}")

            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().casefold()
            if ctype and not (
                ctype.startswith("text/")
                or ctype in ("application/json", "application/xml", "application/xhtml+xml")
            ):
                return _t(f"不支持读取非文本内容（{ctype}）。", f"Unsupported non-text content type: {ctype}")

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                chunks.append(chunk)
                total += len(chunk)
                if total >= _MAX_FETCH_BYTES:
                    break
            raw_text = b"".join(chunks).decode("utf-8", errors="replace")

            if "html" in ctype or raw_text.lstrip().startswith("<"):
                title, body = extract_readable_text(raw_text)
            else:
                title, body = "", raw_text.strip()

            if len(body) > max_chars:
                body = body[:max_chars] + "\n... (truncated)"
            header = f"URL: {current}" + (f"\nTitle: {title}" if title else "")
            return header + "\n\n" + (body or "(empty page)")

    return _t(f"重定向次数过多：{raw_url}", f"Too many redirects fetching {raw_url}")


WEB_FETCH = Tool(
    name="web_fetch",
    description=_t(
        "抓取公网网页正文并提取纯文本（自动阻止内网与本机地址）。只在搜索摘要不够用或用户给了具体网址时调用。",
        "Fetch a public http/https webpage and extract readable plain text. Use only when "
        "search snippets are insufficient or the user gave a specific URL.",
    ),
    capability=Capability.READ,
    budget_ms=5000,
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "Public http:// or https:// URL to fetch."},
            "max_chars": {"type": "integer", "description": "Max characters of extracted text (default 4000, max 8000)."},
        },
        "required": ["url"],
    },
    handler=_web_fetch,
    label=_t("读网页", "Fetch"),
)


WEB_TOOLS: tuple[Tool, ...] = (
    WEB_SEARCH,
    WEB_FETCH,
)
