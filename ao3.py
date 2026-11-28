# -*- coding: utf-8 -*-
"""AO3 的取数层：一个出口（`get`）、三个解析器（作品页正文 / 搜索页 / 作品页元数据）。

为什么把网络收在一处：AO3 是志愿者站点，而且按出口 IP 限流。整个服务只有
`get()` 会出网，限速、重试、缓存、失败话术全在这一个函数里，别的模块再怎么
加都不用重复考虑「会不会把 AO3 打疼」。
"""
from __future__ import annotations

import os
import re
import time
from html.parser import HTMLParser
from typing import Any, Iterable, Optional

import requests

try:
    # AO3 前面是 Cloudflare：普通 HTTP 客户端的 TLS 指纹在机房出口上常被挡（实测 525）。
    # 浏览器指纹更容易过，没装就退回 requests（不报错，只是成功率低一点）。
    # ⚠️ 它治不了「出口 IP 被 AO3 记上」—— 那种情况连真 Chrome 打开也是 418。
    from curl_cffi import requests as _curl_cffi
except ImportError:  # pragma: no cover
    _curl_cffi = None

# 默认官方站；本地跑可指到第三方镜像。机房出口多数镜像会跳回官方，别指望这条绕封锁。
BASE = (os.environ.get("AO3_BASE") or "https://archiveofourown.org").rstrip("/")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# 15 秒放弃：多数 MCP 客户端 20 秒超时，服务端等得比客户端还久，调用方只会看到「超时」。
FETCH_TIMEOUT = 15
# 同一个页面 10 分钟内只抓一次。搜索 → 看简介 → 读正文 是连着发生的，
# 三件工具共用一份 HTML，AO3 只被访问一次。
# 想让缓存跨小时累积（进程常驻时才有意义），把 AO3_CACHE_TTL 放大到天级：
# AO3_CACHE_TTL=604800（7 天）+ AO3_CACHE_PAGES=500，读过的东西就不再回头去问 AO3。
PAGE_TTL = float(os.environ.get("AO3_CACHE_TTL") or 600)
CACHE_PAGES = int(os.environ.get("AO3_CACHE_PAGES") or 16)   # 超了丢最早的

# 两次出网之间至少隔这么久。AO3 源码里写的阈值是 300 秒 300 次，但 FanFicReadeR 作者的
# 实测结论是「降到每 5.5 秒一个请求才能持续跑」。请求不隔开，攒出来的就是 429。
MIN_INTERVAL = float(os.environ.get("AO3_MIN_INTERVAL") or 6)

_session: Any = None
_pages: dict[str, tuple[float, str]] = {}
# AO3 的限流页带 Retry-After（AO3-6344 里明确写着是给脚本读的）。它说等多少秒就等多少秒，
# 这段时间内不再出网：每次白撞一次，只会把等待时间越拖越长，也白占调用方的 20 秒超时。
_cooldown_until = 0.0
_next_fetch_at = 0.0


class Ao3Unavailable(Exception):
    """AO3 没给页面（挡了 / 挂了 / 没这篇）。消息直接给模型看，所以写人话。

    `status` 记着 HTTP 码，让上层能按「为什么没给」给出不同的下一步建议 ——
    比如 404 对自动补全和对作品页是两件完全不同的事。
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------- 网络
def _http():
    """一个进程一个 session（cookie 自己带着）：curl_cffi 优先，浏览器指纹。"""
    global _session
    if _session is None:
        if _curl_cffi is not None:
            # AO3 的 Cloudflare 对 chrome 指纹回 403 challenge，safari 指纹实测 200 放行。
            # 机房出口仍会被挡；AO3_PROXY 填住宅代理（http://user:pass@host:port）走另一个出口。
            proxy = os.environ.get("AO3_PROXY") or None
            _session = _curl_cffi.Session(
                impersonate="safari", timeout=FETCH_TIMEOUT,
                proxies={"http": proxy, "https": proxy} if proxy else None,
                headers={"Accept-Language": "en-US,en;q=0.9"},
            )
        else:
            _session = requests.Session()
            _session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return _session


def _pairs(params: dict | Iterable[tuple[str, str]] | None) -> list[tuple[str, str]]:
    """AO3 的筛选有一堆重复键（category_ids[]），dict 表达不了，统一成有序对。"""
    if not params:
        return []
    if isinstance(params, dict):
        return [(str(k), str(v)) for k, v in params.items() if v is not None]
    return [(str(k), str(v)) for k, v in params if v is not None]


def _cache_key(path: str, pairs: list[tuple[str, str]]) -> str:
    return path + "?" + "&".join(f"{k}={v}" for k, v in pairs)


def clear_cache() -> None:
    global _next_fetch_at
    _pages.clear()
    _next_fetch_at = 0.0


def cache_size() -> int:
    """缓存里现在有几页（给 /health 看）。"""
    return len(_pages)


def _retry_after(resp) -> Optional[int]:
    """AO3 限流时给的是秒数（Retry-After: 300）。读不懂就当没给。"""
    raw = str(resp.headers.get("retry-after") or "").strip()
    return int(raw) if raw.isdigit() else None


def _wait_text(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} 秒"
    return f"{seconds} 秒（约 {round(seconds / 60)} 分钟）"


def get(path: str, params: dict | Iterable[tuple[str, str]] | None = None) -> str:
    """带缓存、带人话报错的 GET。整个仓库只有这里会出网。"""
    global _cooldown_until, _next_fetch_at
    pairs = _pairs(params)
    key = _cache_key(path, pairs)
    hit = _pages.get(key)
    if hit and time.time() - hit[0] < PAGE_TTL:
        return hit[1]

    url = path if path.startswith("http") else BASE + path

    left = _cooldown_until - time.time()
    if left > 0:
        raise Ao3Unavailable(
            f"AO3 刚回过限流，它自己要求再等 {_wait_text(round(left))} 才放行（Retry-After）。"
            f"现在撞它只会把等待时间续上",
            429,
        )

    # 把请求摊开。这里睡的是自己的时间，不是 AO3 的额度。
    gap = _next_fetch_at - time.time()
    if gap > 0:
        time.sleep(gap)
    _next_fetch_at = time.time() + MIN_INTERVAL

    try:
        resp = _http().get(url, params=pairs or None, timeout=FETCH_TIMEOUT)
    except Exception as exc:  # noqa: BLE001  requests / curl_cffi 的异常没有共同基类
        raise Ao3Unavailable(
            f"连不上 AO3（{type(exc).__name__}），可能是网络出口被挡了"
        ) from exc

    if resp.status_code == 200:
        html = resp.text
    elif resp.status_code == 404:
        raise Ao3Unavailable("AO3 上没有这个页面（404），作品号或链接可能贴错了", 404)
    elif resp.status_code in (429, 503):
        wait = _retry_after(resp)
        if wait:
            _cooldown_until = time.time() + wait
            raise Ao3Unavailable(
                f"AO3 把这台机器限流了（HTTP {resp.status_code}），它要求等 {_wait_text(wait)} 再试 —— "
                f"这是 AO3 按出口 IP 算的额度，跟链接对不对无关。等到了再调用就行，中间别重试",
                resp.status_code,
            )
        raise Ao3Unavailable(
            f"AO3 这会儿不给页面（HTTP {resp.status_code}），多半是限流或维护；"
            f"它没给 Retry-After，只能隔几分钟再试 —— otwstatus.org 上有官方状态",
            resp.status_code,
        )
    elif resp.status_code in (403, 418):
        # 403 是 Cloudflare 的挑战页（要跑 JS）；418 既可能是限流，也可能是整站维护页
        raise Ao3Unavailable(
            f"AO3 这会儿不给页面（HTTP {resp.status_code}）。这是它那头的状态，不是我读错链接："
            f"可能是限流，也可能是整站维护 —— otwstatus.org 上有官方状态。"
            f"等一会儿再试；反复这样才是这台机器的出口被盯上了",
            resp.status_code,
        )
    else:
        raise Ao3Unavailable(f"AO3 回了 HTTP {resp.status_code}", resp.status_code)

    _pages[key] = (time.time(), html)
    if len(_pages) > CACHE_PAGES:
        _pages.pop(min(_pages, key=lambda k: _pages[k][0]))
    return html


def work_id_of(work: str) -> str:
    """接受作品链接（/works/1234567）、带章节的链接，或纯数字 id。"""
    text = str(work or "").strip()
    m = re.search(r"/works/(\d+)", text)
    if m:
        return m.group(1)
    if text.isdigit():
        return text
    raise Ao3Unavailable(
        f"认不出这个作品：{text[:80]}。给 archiveofourown.org/works/数字 这样的链接，或直接给数字"
    )


def _num(text: str) -> int:
    m = re.search(r"[\d,]+", text or "")
    return int(m.group(0).replace(",", "")) if m else 0


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


# --------------------------------------------------------------- 作品页正文
# 正文里的块级标签：进出都当换行，否则 <h3>Chapter Text</h3><p>正文 会粘成一行。
_BLOCKS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "li", "br"}


class _WorkPage(HTMLParser):
    """从作品页抠出标题 / 作者 / 各章正文，只用标准库。

    正文的判定刻意写得松：**div.userstuff 且祖先里有 div#chapters**，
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
        self._grab_for = ""       # 正在攒文字的字段：title / author / chapter
        self._grab: list[str] = []
        self._buf: list[str] = []
        self._chapter_title: Optional[str] = None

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
            text = _clean("".join(self._grab))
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


def parse_work(html: str) -> tuple[str, str, str]:
    """作品页 HTML -> (标题, 作者, 正文)。多章时每章带 "## 章名"。"""
    page = _WorkPage()
    page.feed(html)
    page.close()
    blocks = []
    for i, (label, text) in enumerate(page.chapters, start=1):
        blocks.append(f"## {label or f'第 {i} 章'}\n\n{text}")
    body = "\n\n".join(blocks)
    if not body.strip():
        raise Ao3Unavailable("页面抓到了但正文是空的（AO3 改了页面结构，或者这篇要登录才给看）")
    return page.title or "（无标题）", page.author or "", body


# ------------------------------------------------------------- 搜索页解析
_RATINGS = {"general": "10", "general audiences": "10", "g": "10",
            "teen": "13", "teen and up": "13", "teen and up audiences": "13", "t": "13",
            "mature": "17", "m": "17",
            "explicit": "18", "e": "18",
            "not rated": "9", "unrated": "9"}
_SORTS = {"relevance": "_score", "kudos": "kudos_count", "hits": "hits",
          "comments": "comments_count", "bookmarks": "bookmarks_count",
          "words": "word_count", "date_updated": "revised_at", "updated": "revised_at",
          "date_posted": "created_at", "posted": "created_at"}
_CATEGORIES = {"gen": "21", "f/m": "22", "m/m": "23", "other": "24", "f/f": "116",
               "multi": "2246", "f/f/m": "2246"}
STAT_KEYS = {"words", "kudos", "hits", "bookmarks", "comments", "chapters", "language"}
_TAG_KEYS = {"warnings", "relationships", "characters", "freeforms"}


class _Blurbs(HTMLParser):
    """把搜索结果页的每张卡片拆成一条字典。AO3 的 DOM 是公开事实，照着写。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.works: list[dict] = []
        self.total: Optional[int] = None
        self._li_depth = 0          # 全局 li 层级
        self._blurb_from = 0        # 当前卡片开始的 li 层级，0 = 不在卡片里
        self._cur: Optional[dict] = None
        self._in = False            # 在不在卡片里（不能拿 dict 真假判断：{} 是假的）
        self._box = ""              # 正在攒文字的外层容器：heading / fandoms
        self._box_tag = ""
        self._box_buf: list[str] = []
        self._fandoms_before = 0
        self._grab = ""             # 正在攒文字的字段
        self._grab_tag = ""         # 哪个结束标签才算这段文字结束
        self._buf: list[str] = []

    # ------------------------------------------------------------------ 开始
    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "").split()

        if tag == "li":
            self._li_depth += 1
            if not self._in:
                if "work" in cls and "blurb" in cls:
                    self._blurb_from = self._li_depth
                    self._cur = {}
                    self._in = True
                return
            if not self._grab:
                for key in _TAG_KEYS:
                    if key in cls:
                        self._open(key, "li")
                        return
            return

        if not self._in:       # 卡片外面：只有结果总数
            if tag == "h3" and "heading" in cls and self.total is None and not self._grab:
                self._open("total", "h3")
            return

        if tag == "h4" and "heading" in cls:
            self._box, self._box_tag, self._box_buf = "heading", tag, []
        elif tag == "h5" and "fandoms" in cls:
            # 圈子有时是一串 <a class="tag">，有时直接是文字：两种都要接住
            self._box, self._box_tag, self._box_buf = "fandoms", tag, []
            self._fandoms_before = len(self._cur.setdefault("fandoms", []))
        elif tag == "span" and ("rating" in cls or "category" in cls):
            # 真页面里这两格是图标，字面只有 "G"/"Gen"，全名在 title 属性里
            name = "rating" if "rating" in cls else "category"
            if a.get("title"):
                self._cur[name] = a["title"]
            else:
                self._open(name, "span")
        elif tag == "a" and not self._grab:
            href = a.get("href", "")
            if self._box == "heading" and href.startswith("/works/"):
                m = re.search(r"/works/(\d+)", href)
                if m:
                    self._cur["work_id"] = m.group(1)
                self._open("title", "a")
            elif self._box == "fandoms":
                self._open("fandom", "a")
            elif "author" in a.get("rel", "").split():
                self._open("author", "a")
        elif tag == "blockquote" and "summary" in cls:
            self._open("summary", "blockquote")
        elif tag == "p" and "datetime" in cls:
            self._open("datetime", "p")
        elif tag == "dd":
            for key in STAT_KEYS:
                if key in cls:
                    self._open("stat:" + key, "dd")
                    return

    # ------------------------------------------------------------------ 结束
    def _open(self, name: str, closing_tag: str) -> None:
        self._grab, self._grab_tag, self._buf = name, closing_tag, []

    def handle_endtag(self, tag: str) -> None:
        if self._grab and tag == self._grab_tag:
            text = _clean("".join(self._buf))
            grab, self._grab, self._grab_tag, self._buf = self._grab, "", "", []
            if grab == "total":
                m = re.search(r"([\d,]+)\s+Found", text)
                if m:
                    self.total = _num(m.group(1))
            elif text:
                self._store(grab, text)

        if tag == self._box_tag:
            if self._box == "fandoms":
                text = _clean("".join(self._box_buf))
                if text and len(self._cur.get("fandoms", [])) == self._fandoms_before:
                    self._cur.setdefault("fandoms", []).append(text)
            self._box, self._box_tag, self._box_buf = "", "", []
        if tag == "li":
            if self._in and self._li_depth == self._blurb_from:
                self.works.append(self._cur)
                self._cur, self._in, self._blurb_from = None, False, 0
            self._li_depth = max(0, self._li_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._grab:
            self._buf.append(data)
        if self._box:
            self._box_buf.append(data)

    def _store(self, name: str, text: str) -> None:
        w = self._cur
        if w is None:
            return
        if name == "title":
            w["title"] = text
        elif name == "author":
            w.setdefault("authors", []).append(text)
        elif name == "fandom":
            w.setdefault("fandoms", []).append(text)
        elif name in ("rating", "category"):
            w[name] = text
        elif name == "summary":
            w["summary"] = text
        elif name == "datetime":
            w["updated"] = text
        elif name.startswith("stat:"):
            w[name[5:]] = text
        else:  # warnings / relationships / characters / freeforms
            key = "tags" if name == "freeforms" else name
            w.setdefault(key, []).append(text)


def parse_search_page(html: str) -> tuple[list[dict], Optional[int]]:
    """搜索结果页 -> (每篇一条字典, 总条数/None)。"""
    p = _Blurbs()
    p.feed(html)
    p.close()
    works = []
    for w in p.works:
        works.append({
            "work_id": w.get("work_id", ""),
            "title": w.get("title", ""),
            "authors": w.get("authors") or ["佚名"],
            "fandoms": w.get("fandoms", []),
            "relationships": w.get("relationships", []),
            "characters": w.get("characters", []),
            "tags": w.get("tags", []),
            "rating": w.get("rating", ""),
            "category": w.get("category", ""),
            "summary": w.get("summary", ""),
            "updated": w.get("updated", ""),
            "words": _num(w.get("words", "")),
            "kudos": _num(w.get("kudos", "")),
            "hits": _num(w.get("hits", "")),
            "bookmarks": _num(w.get("bookmarks", "")),
            "comments": _num(w.get("comments", "")),
            "chapters": w.get("chapters", ""),
            "complete": bool(re.match(r"(\d+)/\1$", w.get("chapters", ""))),
            "url": f"{BASE}/works/{w.get('work_id', '')}",
        })
    return works, p.total


def search_params(*, query=None, title=None, author=None, fandom=None,
                  relationship=None, character=None, tags=None, rating=None,
                  categories=None, complete_only=False, word_count=None,
                  language=None, sort_by="relevance", page=1) -> list[tuple[str, str]]:
    """把「人话参数」翻成 AO3 的 work_search[...] 查询串。"""
    pairs: list[tuple[str, str]] = [("work_search[sort_direction]", "desc")]
    simple = {"query": query, "title": title, "creators": author,
              "fandom_names": fandom, "relationship_names": relationship,
              "character_names": character, "freeform_names": tags,
              "word_count": word_count, "language_id": language}
    for key, value in simple.items():
        if value:
            pairs.append((f"work_search[{key}]", str(value)))
    if rating:
        pairs.append(("work_search[rating_ids]", _RATINGS.get(rating.strip().lower(), rating)))
    if complete_only:
        pairs.append(("work_search[complete]", "T"))
    pairs.append(("work_search[sort_column]", _SORTS.get(sort_by.lower().strip(), "_score")))
    for cat in str(categories or "").split(","):
        cat_id = _CATEGORIES.get(cat.strip().lower())
        if cat_id:
            pairs.append(("work_search[category_ids][]", cat_id))
    pairs.append(("page", str(max(1, int(page)))))
    return pairs


# --------------------------------------------------------- 作品页元数据解析
_TAG_DD = {"rating", "warning", "category", "fandom", "relationship", "character", "freeform"}
_STAT_DD = {"language", "words", "chapters", "comments", "kudos", "bookmarks", "hits",
            "published", "status", "collections"}


class _WorkMeta(HTMLParser):
    """作品页上的标签 / 数据 / 简介（正文由 _WorkPage 管，两者复用同一份 HTML）。

    真页面的写法是 `<dl class="work meta group">`，每个类别一个
    `<dd class="rating tags">`，值是一串 `<a class="tag">`。所以按 **dd 的 class**
    判断类别，不依赖外层 dl 的 class —— 靠 dl 判断会在真页面上整块落空。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.authors: list[str] = []
        self.tags: dict[str, list[str]] = {}
        self.stats: dict[str, str] = {}
        self.summary = ""
        self._div = 0
        self._summary_at = 0     # div.summary 打开时的 _div 值
        self._tag_key = ""       # 正在收的标签类别（rating / fandom / …）
        self._tag_hits = 0       # 这个 dd 里已经收到几条 <a class="tag">
        self._dd_buf: list[str] = []
        self._grab = ""
        self._grab_tag = ""
        self._buf: list[str] = []

    def _open(self, name: str, closing_tag: str) -> None:
        self._grab, self._grab_tag, self._buf = name, closing_tag, []

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class", "").split()

        if tag == "div":
            self._div += 1
            if "summary" in cls and not self._summary_at:
                self._summary_at = self._div
            return

        if tag == "dd":
            for key in cls:
                if key in _TAG_DD:
                    self._tag_key, self._tag_hits, self._dd_buf = key, 0, []
                    return
                if key in _STAT_DD:
                    self._open("stat:" + key, "dd")
                    return
            return

        if tag == "a":
            if "tag" in cls and self._tag_key:
                self._open("tagval", "a")
            elif "author" in a.get("rel", "").split():
                self._open("author", "a")
            return

        if tag == "h2" and "title" in cls and not self.title:
            self._open("title", "h2")
            return
        if tag == "blockquote" and self._summary_at:
            self._open("summary", "blockquote")

    def handle_endtag(self, tag: str) -> None:
        if tag == "div":
            if self._summary_at and self._summary_at == self._div:
                self._summary_at = 0
            self._div = max(0, self._div - 1)
            return

        if self._grab and tag == self._grab_tag:
            text = _clean("".join(self._buf))
            grab, self._grab, self._grab_tag, self._buf = self._grab, "", "", []
            if text:
                if grab == "title":
                    self.title = text
                elif grab == "author":
                    if text not in self.authors:
                        self.authors.append(text)
                elif grab == "summary":
                    self.summary = text
                elif grab == "tagval":
                    self.tags.setdefault(self._tag_key, []).append(text)
                    self._tag_hits += 1
                elif grab.startswith("stat:"):
                    self.stats[grab[5:]] = text

        if tag == "dd" and self._tag_key:
            if not self._tag_hits:
                text = _clean("".join(self._dd_buf))
                if text:
                    self.tags.setdefault(self._tag_key, []).append(text)
            self._tag_key, self._tag_hits, self._dd_buf = "", 0, []

    def handle_data(self, data: str) -> None:
        if self._grab:
            self._buf.append(data)
        if self._tag_key:
            self._dd_buf.append(data)


def parse_work_meta(work_id: str, html: str) -> dict:
    """作品页 HTML -> 元数据字典（不含正文）。"""
    p = _WorkMeta()
    p.feed(html)
    p.close()
    chapters = p.stats.get("chapters", "")
    return {
        "work_id": work_id,
        "title": p.title or "（无标题）",
        "authors": p.authors or ["佚名"],
        "rating": ", ".join(p.tags.get("rating", [])),
        "warnings": p.tags.get("warning", []),
        "fandoms": p.tags.get("fandom", []),
        "relationships": p.tags.get("relationship", []),
        "characters": p.tags.get("character", []),
        "tags": p.tags.get("freeform", []),
        "language": p.stats.get("language", ""),
        "words": _num(p.stats.get("words", "")),
        "chapters": chapters,
        "complete": bool(re.match(r"(\d+)/\1$", chapters)),
        "kudos": _num(p.stats.get("kudos", "")),
        "bookmarks": _num(p.stats.get("bookmarks", "")),
        "hits": _num(p.stats.get("hits", "")),
        "comments": _num(p.stats.get("comments", "")),
        "published": p.stats.get("published", ""),
        "updated": p.stats.get("status", ""),
        "summary": p.summary,
        "url": f"{BASE}/works/{work_id}",
    }
