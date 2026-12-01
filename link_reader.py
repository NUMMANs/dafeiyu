"""群聊链接识别：把「群里甩了个链接」变成一条可控的后台理解任务。

这里只做确定性的活（正则提取、垃圾过滤、去重、并发计数），一次模型都不调。
「这个链接要不要读、是分享还是让人干活」交给 brain.judge_tool_need(link_urls=...)。

为什么要独立于回复决策：群里发链接时大肥鱼常常不回话（没人 @、没接话茬），
如果等「决定回复」才去读，链接就永远读不到。所以入口处静默派单，结果走 L3 注文，
等后面有人聊到，她自然就懂了。
"""

from __future__ import annotations

import html
import http.client
import ipaddress
import json
import re
import socket
import time
from functools import lru_cache
from urllib.parse import parse_qsl, quote, urljoin, urlsplit

# 微信里链接常带的包裹字符、尾随中文标点，都要切干净再交给工具
_URL_RE = re.compile(r"https?://[^\s<>'\"（）【】「」《》]+", re.I)
_WWW_RE = re.compile(
    r"(?<![\w/])(www\.[a-z0-9.-]+\.[a-z]{2,}(?:/[^\s<>'\"（）【】「」《》]*)?)",
    re.I,
)
_TRAILING_CHARS = "，。！？、；：,.!?;:）)》】」』》\"'…—-~·|/>"

# 明显不是「值得读的文章」：图片/表情/文件直链，交给工具只会浪费一次调用
_SKIP_EXTS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico", ".heic",
    ".pdf", ".zip", ".rar", ".7z", ".apk", ".exe", ".msi", ".dmg", ".iso",
    ".mp3", ".mp4", ".m4a", ".wav", ".avi", ".mov", ".mkv", ".flv",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".torrent",
)
_SKIP_HOST_PARTS = (
    "qpic.cn",          # 微信图片 / 公众号封面
    "qlogo.cn",         # 头像
    "res.wx.qq.com",    # 微信静态资源
    "mmbiz.qpic.cn",
)
_FAKE_IP_SUBNET = ipaddress.ip_network("198.18.0.0/15")


def _clean(raw: str) -> str:
    u = (raw or "").strip()
    # 正则会一路吃到下一个空格，中文标点后面基本都是群友的话、不是网址的一部分；
    # 先在这里截断，免得「https://x.com/a。还有这个」被当成一个超长 URL。
    for i, ch in enumerate(u):
        if ch in "，。！？、；：":
            u = u[:i]
            break
    while u and u[-1] in _TRAILING_CHARS:
        u = u[:-1]
    # 微信偶尔会把 & 转义成 &，还原一下免得后端参数被截断
    return u.replace("&" + "amp;", "&")


def should_skip(url: str) -> bool:
    """图片、表情、软件安装包这类直链不值得派活去「理解」。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    path = (parts.path or "").lower()
    if path.endswith(_SKIP_EXTS):
        return True
    host = (parts.netloc or "").lower()
    return any(p in host for p in _SKIP_HOST_PARTS)


def extract_urls(text: str, max_urls: int = 2) -> list[str]:
    """从一条群消息里抽出值得读的链接，按出现顺序去重，最多 max_urls 个。"""
    raw = text or ""
    found: list[str] = []

    for m in _URL_RE.finditer(raw):
        u = _clean(m.group(0))
        if u.startswith(("http://", "https://")):
            found.append(u)

    # 没带协议的 www.xxx.com 也认，补成 https（微信里偶尔就是纯文本）
    if len(found) < max_urls:
        for m in _WWW_RE.finditer(raw):
            u = _clean("https://" + m.group(1))
            if u not in found:
                found.append(u)

    out: list[str] = []
    for u in found:
        if len(u) < 12 or should_skip(u) or u in out:
            continue
        out.append(u)
        if len(out) >= max(1, max_urls):
            break
    return out


def describe(url: str) -> str:
    """给判定器/日志看的简短描述，不联网。"""
    try:
        p = urlsplit(url)
        return f"{p.netloc or url}{p.path or ''}"[:80]
    except ValueError:
        return url[:80]


@lru_cache(maxsize=24)
def _resolve_fake_ip_host(host: str) -> tuple[str, ...]:
    """Resolve public DNS when a transparent proxy only provides benchmark addresses."""
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z][a-z0-9-]*\.?", host, re.I):
        return ()
    conn = http.client.HTTPSConnection("1.1.1.1", timeout=4.0)
    try:
        conn.request("GET", f"/dns-query?name={host}&type=A", headers={"Accept": "application/dns-json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("DNS over HTTPS unavailable")
        data = json.loads(response.read(16384))
        if data.get("Status") != 0 or data.get("TC"):
            raise ValueError("no public DNS answer")
        addresses = tuple(answer.get("data") for answer in data.get("Answer", [])
                          if isinstance(answer, dict) and answer.get("type") == 1
                          and isinstance(answer.get("data"), str))
        if not addresses:
            raise ValueError("no public A record")
        return addresses
    except http.client.HTTPException as exc:
        raise OSError("DNS over HTTPS failed") from exc
    finally:
        conn.close()


def _public_target(url: str):
    """Validate the destination and resolve addresses to pin the HTTP connection."""
    if len(url) > 2200 or any(c.isspace() or ord(c) < 32 or c == "\\" for c in url):
        raise ValueError("invalid URL")
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("expected a public HTTP(S) URL without credentials")
    port = 443 if parsed.scheme == "https" else 80
    if parsed.port not in (None, port):
        raise ValueError("unsupported port")
    host = parsed.hostname.encode("idna").decode("ascii")
    result = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = tuple(dict.fromkeys(row[4][0] for row in result))
    if addresses and all(ipaddress.ip_address(addr) in _FAKE_IP_SUBNET for addr in addresses):
        addresses = _resolve_fake_ip_host(host)
    for addr in addresses:
        ip = ipaddress.ip_address(addr)
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            raise ValueError("non-public destination")
    if not addresses:
        raise ValueError("unresolved destination")
    return parsed, host, port, addresses


def is_public_url(url: str) -> bool:
    try:
        _public_target(url)
        return True
    except (OSError, ValueError):
        return False


def can_share_reader_url(url: str) -> bool:
    return is_public_url(url) and not any(
        re.search(r"token|secret|signature|auth|session|password|credential|^key$", name, re.I)
        for name, _ in parse_qsl(urlsplit(url).query)
    )


def _request_text(url: str, timeout: float, *, jina: bool = False) -> str:
    deadline = time.monotonic() + timeout
    for _ in range(4):
        parsed, host, port, addresses = _public_target(url)
        if jina and (host != "r.jina.ai" or parsed.scheme != "https"):
            return ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return ""
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port, timeout=remaining)

        def connect(_address, _timeout, source_address=None):
            for ip in addresses:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    return socket.create_connection((ip, port), left, source_address)
                except OSError:
                    continue
            raise OSError("no reachable public address")

        conn._create_connection = connect
        path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            path += "?" + quote(parsed.query, safe="/?%:@!$&'()*+,;=-._~")
        headers = {"User-Agent": "Mozilla/5.0", "Accept-Language": "zh-CN,zh;q=0.9"}
        if jina:
            headers.update({"X-Return-Format": "markdown", "X-Timeout": "14"})
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            if resp.status in {301, 302, 303, 307, 308} and resp.getheader("Location"):
                url = urljoin(url, resp.getheader("Location"))
                continue
            content_type = resp.getheader("Content-Type", "").lower()
            if resp.status != 200 or not any(t in content_type for t in ("text/", "application/xhtml+xml")):
                return ""
            chunks = bytearray()
            while len(chunks) < 400_000:
                if time.monotonic() >= deadline:
                    return ""
                chunk = resp.read1(min(16384, 400_000 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            encoding = re.search(r"charset\s*=\s*[\"']?([a-z0-9_-]+)", content_type)
            return chunks.decode(encoding[1] if encoding else "utf-8", errors="replace")
        finally:
            conn.close()
    return ""


def _page_body(raw: str, markdown: bool = False) -> str:
    if markdown:
        _, separator, body = raw.partition("Markdown Content:")
        plain = body if separator else raw
        if re.search(r"(?:/account/unhuman\?|\bneed_login=true\b|\b(?:403|429) (?:Forbidden|Too Many Requests)\b)",
                     plain[:500], re.I):
            return ""
        plain = re.sub(r"!\[[^\]]*\]\([^\n]*?\)", " ", plain)
        plain = re.sub(r"\[([^\]\n]+)\]\([^\n]*?\)", r"\1", plain)
    else:
        match = re.search(r"<(article|main)\b[^>]*>(.*?)</\1>", raw, re.S | re.I)
        scope = match.group(2) if match else raw
        scope = re.sub(r"<(head|script|style|noscript|svg|nav|header|footer|aside)\b[^>]*>.*?</\1>",
                       " ", scope, flags=re.S | re.I)
        plain = html.unescape(re.sub(r"<[^>]+>", " ", scope))
    plain = " ".join(plain.split())
    if len(plain) < 150 or re.search(
        r"enable javascript|javascript is required|verify you are human|captcha required|"
        r"请开启\s*javascript|请在微信客户端打开|需要验证访问|访问受限|安全验证|登录后继续|页面加载中|just a moment\.\.\.",
        plain[:400], re.I,
    ):
        return ""
    return plain


def fetch_page_text(url: str, *, enable_jina: bool, max_chars: int = 1800) -> str:
    """Fetch a public article directly, falling back to Reader for empty/JS pages."""
    try:
        direct = _page_body(_request_text(url, timeout=8.0))
    except ValueError:
        return ""
    except (OSError, http.client.HTTPException, LookupError):
        direct = ""
    if direct or not enable_jina or not can_share_reader_url(url):
        return direct[:max_chars]
    parsed = urlsplit(url)
    try:
        reader_url = "https://r.jina.ai/" + parsed._replace(fragment="").geturl()
        return _page_body(_request_text(reader_url, timeout=15.0, jina=True), markdown=True)[:max_chars]
    except (OSError, ValueError, http.client.HTTPException, LookupError):
        return ""


class LinkLimiter:
    """每群并发 1 个链接任务 + 同 URL 一段时间不重复读 + 忙时排队补派。

    纯内存即可：重启后最坏是同一个链接再读一次，L3 注文按内容去重不会串。
    """

    def __init__(self, seen_ttl_sec: float = 7200.0) -> None:
        self.seen_ttl = max(60.0, float(seen_ttl_sec))
        self._seen: dict[tuple[str, str], float] = {}
        self._running: dict[str, float] = {}       # group -> 到期时间
        self._queued: dict[str, list[str]] = {}    # group -> 忙时攒下的 URL

    def _sweep(self, now: float) -> None:
        if len(self._seen) > 400:
            self._seen = {
                k: ts for k, ts in self._seen.items() if now - ts < self.seen_ttl
            }

    def is_seen(self, group_id: str, url: str, now: float | None = None) -> bool:
        now = now or time.time()
        ts = self._seen.get((group_id, url))
        if ts is None:
            return False
        if now - ts >= self.seen_ttl:
            self._seen.pop((group_id, url), None)
            return False
        return True

    def mark_seen(self, group_id: str, urls: list[str], now: float | None = None) -> None:
        now = now or time.time()
        self._sweep(now)
        for u in urls:
            self._seen[(group_id, u)] = now

    def is_busy(self, group_id: str, now: float | None = None) -> bool:
        now = now or time.time()
        return float(self._running.get(group_id) or 0) > now

    def mark_running(self, group_id: str, timeout_sec: float, now: float | None = None) -> None:
        now = now or time.time()
        self._running[group_id] = now + max(30.0, float(timeout_sec))

    def release(self, group_id: str) -> None:
        self._running.pop(group_id, None)

    def queue(self, group_id: str, urls: list[str]) -> None:
        if not urls:
            return
        bucket = self._queued.setdefault(group_id, [])
        for u in urls:
            if u not in bucket:
                bucket.append(u)
        self._queued[group_id] = bucket[-6:]

    def pop_queued(self, group_id: str) -> list[str]:
        return self._queued.pop(group_id, [])

    def fresh(self, group_id: str, urls: list[str]) -> list[str]:
        """过滤掉刚读过的，返回真正需要派的链接。"""
        now = time.time()
        self._sweep(now)
        return [u for u in urls if not self.is_seen(group_id, u, now)]
