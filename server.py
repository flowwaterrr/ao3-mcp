# 
# AO3 阅读 MCP —— 一件工具：读一篇同人文的正文。
# 
# 只依赖 fastmcp + requests（curl_cffi 可选，用来发浏览器指纹的 TLS 握手）。
# 正文解析用标准库 html.parser，不引 BeautifulSoup。
# 
# 跑法：
#     python server.py                # stdio（Claude Desktop / 大多数客户端）
#     python server.py --http 8765    # Streamable HTTP，端点是 /mcp
# 
from __future__ import annotations

import os
import re
import sys
import time
from html.parser import HTMLParser
from typing import Any, Optional

import requests
from fastmcp import FastMCP

try:
    # AO3 前面是 Cloudflare，云端出口打它实测 525/522。浏览器指纹的客户端通常更容易过；
    # 没装也能跑，会退回 requests。
    # ⚠️ 它治不了「IP 被 AO3 临时封」—— 那种情况连真 Chrome 打开也是 418
    # "Request temporarily denied"，只能等或换出口。
    from curl_cffi import requests as _curl_cffi
except ImportError:  # pragma: no cover
    _curl_cffi = None

AO3 = "https://archiveofourown.org"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# 一次给模型这么长就够读了；12,000 留出抬头/续读提示的余量，不至于读着读着被别人截断。
PART_CHARS = 12_000
# 同一篇文的正文缓存 10 分钟：要第 2 段时不必再抓一次 AO3（省一次往返，也不骚扰 AO3）。
CACHE_TTL = 600.0
# 15 秒就放弃：多数 MCP 客户端 20 秒超时，服务端等更久，调用方只会看到「超时」。
FETCH_TIMEOUT = 15

mcp = FastMCP(
    "ao3",
    instructions="读 AO3（archiveofourown.org）上的同人文正文。给作品链接或作品号就能读。",
)

_session: Any = None
_cache: dict[str, tuple[float, str, str, str]] = {}


def _http():
    """一个进程一个 session（cookie 自己带着）：curl_cffi 优先，浏览器指纹。"""
    global _session
    if _session is None:
        if _curl_cffi is not None:
            _session = _curl_cffi.Session(impersonate="chrome", timeout=FETCH_TIMEOUT,
                                          headers={"Accept-Language": "en-US,en;q=0.9"})
        else:
            _session = requests.Session()
            _session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return _session


# 正文里的块级标签：进出都当换行，否则 <h3>Chapter Text</h3><p>正文 会粘成一行。
_BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "li", "br"}


class Ao3Unavailable(Exception):
    """AO3 没给页面（挡了 / 挂了 / 没这篇）。消息直接给模型看，所以要人话。"""


def _get(path: str, params: Optional[dict[str, Any]] = None) -> str:
    try:
        resp = _http().get(AO3 + path, params=params, timeout=FETCH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001  （requests / curl_cffi 的异常不是一个基类）
        raise Ao3Unavailable(f"连不上 AO3（{type(exc).__name__}），可能是网络出口被挡了") from exc
    if resp.status_code == 200:
        return resp.text
    if resp.status_code == 404:
        raise Ao3Unavailable("AO3 上没有这个作品号（404），链接可能贴错了")
    if resp.status_code in (403, 418, 429, 503):
        raise Ao3Unavailable(
            f"AO3 这会儿把请求挡了（HTTP {resp.status_code}，这是它自己的限流，不是我读错链接）。"
            f"等几分钟再试；反复这样就是这台机器的出口 IP 被 AO3 盯上了"
        )
    raise Ao3Unavailable(f"AO3 回了 HTTP {resp.status_code}")


class _WorkPage(HTMLParser):
    """从作品页抠出标题 / 作者 / 各章正文，只用标准库。

    正文的判定条件刻意写得松：**div.userstuff 且祖先里有 div#chapters**，
    而不是「div.chapter > div.userstuff」—— 单章作品根本没有 div.chapter 那一层
    （实测踩到：按「必须有 chapter」写，单章作品解析出 0 字，而 0 字会被当成
    「这篇没正文」，于是明明能读却说读不到）。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.author = ""
        self.chapters: list[tuple[Optional[str], str]] = []
        self._div = 0             # 打开着的 div 数（进出配平用）
        self._in_chapters = 0     # div#chapters 打开时的 _div 值，0 = 不在里面
        self._skip = 0            # div.notes / div.end 打开时的 _div 值（这些不是正文）
        self._us = 0              # div.userstuff 打开时的 _div 值
        self._grab_for = ""       # 正在攒文字的字段："title" / "author" / "chapter"
        self._grab: list[str] = []
        self._buf: list[str] = []
        self._chapter_title: Optional[str] = None

    # ------------------------------------------------------------------ 解析
    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "").split()

        if tag == "div":
            self._div += 1
            if a.get("id") == "chapters":
                self._in_chapters = self._div
            elif self._in_chapters:
                if "notes" in cls or "end" in cls:
                    self._skip = self._skip or self._div
                if "chapter" in cls:
                    self._flush()          # 上一章到此为止
                if "userstuff" in cls and not self._skip and not self._us:
                    self._us = self._div
            return

        if tag in ("h2", "h3") and "title" in cls and not self._grab_for:
            # 章标题在 div#chapters 里面；作品标题（h2.title.heading）在外面
            if self._in_chapters:
                self._grab_for = "chapter"
            elif tag == "h2" and not self.title:
                self._grab_for = "title"
            if self._grab_for:
                self._grab = []
            return

        if tag == "a" and "author" in a.get("rel", "").split() and not self._grab_for:
            self._grab_for = "author"
            self._grab = []
            return

        if self._us and not self._skip and tag in _BLOCKS:
            self._buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self._us and not self._skip and tag in _BLOCKS:
            self._buf.append("\n")
        if tag == "div":
            if self._us and self._us == self._div:
                self._us = 0
                self._buf.append("\n\n")
            if self._skip and self._skip == self._div:
                self._skip = 0
            if self._in_chapters and self._in_chapters == self._div:
                self._flush()
                self._in_chapters = 0
            self._div = max(0, self._div - 1)
            return

        if tag in ("h2", "h3", "a") and self._grab_for:
            text = re.sub(r"\s+", " ", "".join(self._grab)).strip()
            if self._grab_for == "title":
                self.title = text
            elif self._grab_for == "author":
                self.author = text
            elif text:
                self._chapter_title = text
            self._grab_for, self._grab = "", []

    def handle_data(self, data: str) -> None:
        if self._grab_for:
            self._grab.append(data)
        if self._us and not self._skip:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()

    # ------------------------------------------------------------------ 收尾
    def _flush(self) -> None:
        text = "".join(self._buf)
        self._buf = []
        # AO3 在正文开头塞一个 <h3 class="landmark heading">Chapter Text</h3>
        text = re.sub(r"(?m)^\s*Chapter Text\s*$", "", text)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"(\n\s*){3,}", "\n\n", text).strip()
        if text:
            self.chapters.append((self._chapter_title, text))
        self._chapter_title = None


def _work_id(work: str) -> str:
    """接受作品链接（/works/4701869）或纯数字 id。"""
    text = str(work or "").strip()
    m = re.search(r"/works/(\d+)", text)
    if m:
        return m.group(1)
    if text.isdigit():
        return text
    raise Ao3Unavailable(f"认不出这个作品：{text[:80]}。给 archiveofourown.org/works/数字 这样的链接，或直接给数字")


def parse_work(html: str) -> tuple[str, str, str]:
    """作品页 HTML -> (标题, 作者, 正文)。正文里一章一段，带 "## 章名"。"""
    page = _WorkPage()
    page.feed(html)
    page.close()
    title = page.title or "（无标题）"
    author = page.author or ""
    blocks = []
    for i, (label, text) in enumerate(page.chapters, start=1):
        blocks.append(f"## {label or f'第 {i} 章'}\n\n{text}")
    body = "\n\n".join(blocks)
    if not body.strip():
        raise Ao3Unavailable("页面抓到了但正文是空的（AO3 改了页面结构，或者这篇要登录才给看）")
    return title, author, body


def _load(work_id: str) -> tuple[str, str, str]:
    hit = _cache.get(work_id)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1], hit[2], hit[3]
    # view_full_work：整篇一次给，免得每章一页（作者禁了整篇视图的话只回第一章）
    html = _get(f"/works/{work_id}", {"view_adult": "true", "view_full_work": "true"})
    title, author, body = parse_work(html)
    _cache[work_id] = (time.time(), title, author, body)
    if len(_cache) > 8:  # 只留最近几篇，别在进程里攒正文
        _cache.pop(min(_cache, key=lambda k: _cache[k][0]))
    return title, author, body


def _split(body: str, size: int = PART_CHARS) -> list[str]:
    """按段落切段：切在自然段之间（除非那一段本身就比一整段还长）。"""
    if len(body) <= size:
        return [body]
    parts, cur = [], ""
    for block in body.split("\n\n"):
        while len(block) > size:
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(block[:size])
            block = block[size:]
        if cur and len(cur) + len(block) + 2 > size:
            parts.append(cur)
            cur = block
        else:
            cur = f"{cur}\n\n{block}" if cur else block
    if cur:
        parts.append(cur)
    return parts


@mcp.tool()
def ao3_read(work: str, part: int = 1) -> str:
    """读一篇 AO3（archiveofourown.org）同人文的正文。

    work: 作品链接（https://archiveofourown.org/works/4701869）或纯数字作品号。
    part: 第几段。长文会被切成约 12,000 字一段；第一次不用传。
          返回的抬头里写着还有几段、下一段该传几。
    """
    try:
        work_id = _work_id(work)
        title, author, body = _load(work_id)
    except Ao3Unavailable as exc:
        return f"读不到：{exc}"

    parts = _split(body)
    try:
        n = int(part or 1)
    except (TypeError, ValueError):
        n = 1
    n = min(max(1, n), len(parts))

    head = f"《{title}》" + (f" — {author}" if author else "")
    head += f"\n{len(body):,} 字 · 第 {n}/{len(parts)} 段"
    if n < len(parts):
        head += f"\n（接着读：ao3_read(work=\"{work_id}\", part={n + 1})）"
    return f"{head}\n\n{parts[n - 1]}"


def http_app(path: str = "/mcp"):
    """给「想把它挂进自己进程」的用法：返回 Starlette ASGI app（自带 lifespan）。

        app = FastAPI(lifespan=ao3_mcp.http_app().lifespan)
        app.mount("/ao3", ao3_mcp.http_app())
    """
    return mcp.http_app(path=path, json_response=True, stateless_http=True)


def _http_port() -> Optional[int]:
    """HTTP 端口：--http N 优先，其次云端注入的 $PORT；都没有 = None（走 stdio）。"""
    if "--http" in sys.argv:
        i = sys.argv.index("--http")
        rest = sys.argv[i + 1:] if len(sys.argv) > i + 1 else []
        if rest and rest[0].isdigit():
            return int(rest[0])
        return int(os.environ.get("PORT", "8080"))  # --http 后面没给数字，用云端的
    if os.environ.get("PORT"):
        return int(os.environ["PORT"])
    return None


if __name__ == "__main__":
    port = _http_port()
    if port is None:
        mcp.run()  # stdio
    else:
        # stateless + json_response：没有会话要维持，一个 POST 进去、一个 JSON 出来 ——
        # 跟 http_app() 挂进别人进程时的行为一致，也让裸 curl 能直接调。
        # 云端（Render）必须 bind 0.0.0.0，只监听 127.0.0.1 外面连不进来；本地仍只听本机。
        host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
        mcp.run(transport="http", host=host, port=port,
                stateless_http=True, json_response=True)
