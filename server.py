# -*- coding: utf-8 -*-
"""AO3 阅读 MCP —— 搜、查 tag、看信息、读正文。四件工具，一个出网口（`ao3.get`）。

设计上只做「取回读者真正要看的东西」：
- 搜索只做筛选和列条目，不替人决定「这篇适合你」；
- 作品信息与正文共用同一份 HTML（10 分钟缓存），所以「先看简介、再读正文」
  对 AO3 只产生一次请求；
- 正文按自然段切成约 12,000 字一段，模型一次读得完，也不会把整本小说塞进上下文。

跑法：
    python server.py                # stdio（Claude Desktop 等客户端自己拉起来）
    python server.py --http 8765    # Streamable HTTP，端点 /mcp
    PORT=10000 python server.py     # 云端（Render）注入端口时自动 bind 0.0.0.0
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Optional

from fastmcp import FastMCP

import ao3

# 一次给模型这么长就够读了；留出抬头/续读提示的余量，不至于读着读着被截断。
PART_CHARS = 12_000
# 一次搜索最多翻几页（每页 20 条）：再多就是替用户下结论了，也容易招限流。
MAX_PAGES = 5

mcp = FastMCP(
    "ao3",
    instructions=(
        "浏览和阅读 AO3（archiveofourown.org）上的同人文。"
        "search_works 按标签/CP/圈子筛，find_tags 把模糊说法对到 AO3 的规范标签，"
        "get_work 看一篇的标签与数据，get_work_text 读正文（长文分段）。"
        "列条目时把摘要和热度如实转述，不要替读者编推荐理由。"
    ),
)

_STARTED = time.time()


@mcp.custom_route("/health", methods=["GET"])
async def health(request):
    """常驻探针（也给缓存看个数）。

    免费档 15 分钟没请求就睡，一睡缓存全清。外部定时器每 10 分钟打一次这里，
    进程就一直醒着，缓存也就留得住 —— 只有读过的东西才在缓存里，别指望它变出内容。
    """
    from starlette.responses import JSONResponse

    return JSONResponse({
        "ok": True,
        "cached_pages": ao3.cache_size(),
        "cache_ttl_seconds": int(ao3.PAGE_TTL),
        "uptime_seconds": int(time.time() - _STARTED),
    })


# --------------------------------------------------------------------- 输出格式
def _join(items: list[str], sep: str = "、") -> str:
    return sep.join(x for x in items if x)


def _blurb(index: int, w: dict) -> str:
    head = f"{index}. 《{w['title']}》 — {_join(w['authors'], ', ')}"
    bits = [f"{w['words']:,} 字" if w["words"] else "", w["chapters"] or "",
            "完结" if w["complete"] else "", f"{w['kudos']:,} kudos" if w["kudos"] else "",
            f"{w['hits']:,} 浏览" if w["hits"] else ""]
    lines = [head, "   " + " · ".join(b for b in bits if b)]
    if w["fandoms"]:
        lines.append("   圈子：" + _join(w["fandoms"][:3]))
    tags = []
    if w["rating"]:
        tags.append("分级：" + w["rating"])
    if w["relationships"]:
        tags.append("CP：" + _join(w["relationships"][:4]))
    if w["tags"]:
        tags.append("标签：" + _join(w["tags"][:8]))
    if tags:
        lines.append("   " + " ｜ ".join(tags))
    if w["summary"]:
        lines.append("   摘要：" + (w["summary"][:220] + "…" if len(w["summary"]) > 220 else w["summary"]))
    lines.append("   " + w["url"])
    return "\n".join(lines)


def _split(body: str, size: int = PART_CHARS) -> list[str]:
    """按自然段切段：只在段落之间切（除非那一段本身就比一整段还长）。"""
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


# ------------------------------------------------------------------- 四件工具
@mcp.tool()
def search_works(
    query: str = "",
    title: str = "",
    author: str = "",
    fandom: str = "",
    relationship: str = "",
    character: str = "",
    tags: str = "",
    rating: str = "",
    categories: str = "",
    complete_only: bool = False,
    word_count: str = "",
    language: str = "",
    sort_by: str = "relevance",
    page: int = 1,
    pages: int = 1,
) -> str:
    """在 AO3 上搜同人。每页 20 条。

    query: 全文关键词（标题+简介+标签，最宽但最杂）。
    title / author: 标题、作者名。
    fandom / relationship / character / tags: 圈子、CP、角色、自由标签。多个用逗号隔开；
            AO3 的标签要「规范名」，中文/简称先用 find_tags 对一下（如 原神 | Genshin Impact）。
    rating: general / teen / mature / explicit / not rated。
    categories: gen / f/m / m/m / f/f / multi，多个用逗号。
    complete_only: 只要完结的。
    word_count: AO3 语法，如 "5000-20000"、">10000"。
    sort_by: relevance（默认）/ kudos / hits / comments / bookmarks / words /
             date_updated / date_posted。
    page / pages: 从第几页开始、翻几页（最多 5）。
    """
    pages = max(1, min(int(pages or 1), MAX_PAGES))
    start = max(1, int(page or 1))
    total = None
    rows: list[dict] = []
    try:
        for p in range(start, start + pages):
            params = ao3.search_params(
                query=query, title=title, author=author, fandom=fandom,
                relationship=relationship, character=character, tags=tags,
                rating=rating, categories=categories, complete_only=complete_only,
                word_count=word_count, language=language, sort_by=sort_by, page=p,
            )
            found, total = ao3.parse_search_page(ao3.get("/works/search", params))
            rows.extend(found)
            if not found:          # 翻到底了就别再白打一次 AO3
                break
    except ao3.Ao3Unavailable as exc:
        if exc.status in (403, 418, 429, 503):
            # 降级/恢复期最常见的就是「搜索关了、作品页还开着」——把下一步说清楚
            return (f"搜不到：{exc}\n"
                    f"如果 AO3 是把搜索关着而作品页还开着，给已知作品号用 get_work / get_work_text 仍然读得到。")
        return f"搜不到：{exc}"
    except Exception as exc:  # noqa: BLE001  解析器遇到没见过的页面也得说人话
        return f"搜不到：解析 AO3 结果页出错（{type(exc).__name__}），页面结构可能变了"

    if not rows:
        return "没有符合条件的结果。放宽一两个条件（比如去掉 tags，或把 rating 留空）再试。"

    head = f"共 {total:,} 篇" if total is not None else f"取回 {len(rows)} 篇"
    if pages > 1 or start > 1:
        head += f"（第 {start}~{start + pages - 1} 页，本次 {len(rows)} 篇）"
    blocks = [_blurb(i, w) for i, w in enumerate(rows, start=1)]
    return head + "\n\n" + "\n\n".join(blocks)


@mcp.tool()
def find_tags(term: str, kind: str = "tag") -> str:
    """把模糊说法对到 AO3 的规范标签名（搜索前用，避免因为写法不同搜成空）。

    term: 想找的词，如 "genshin"、"time travel"、"harry potter"。
    kind: tag（自由标签，默认）/ fandom（圈子）/ relationship（CP）/ character（角色）。
    """
    if kind not in ("tag", "fandom", "relationship", "character"):
        kind = "tag"
    try:
        raw = ao3.get(f"/autocomplete/{kind}.json", {"term": term})
    except ao3.Ao3Unavailable as exc:
        if exc.status in (403, 404, 503):
            # 自动补全是动态接口，降级时最先被关的就是它
            return (f"查不到标签：AO3 的自动补全这会儿没开（HTTP {exc.status}）。"
                    f"降级/恢复期它经常是关的 —— 直接把标签名写进 search_works(tags=…)，"
                    f"或者先用 search_works(query=…) 撞一下。")
        return f"查不到标签：{exc}"
    try:
        items = json.loads(raw)
    except json.JSONDecodeError:
        return "查不到标签：AO3 的自动补全没回 JSON（可能被限流页拦了）"
    names = [it.get("name", "") for it in items if isinstance(it, dict)]
    names = [n for n in names if n][:20]
    if not names:
        return f"AO3 没有以「{term}」开头的{kind}。换个更短的词，或直接用 search_works 的 query。"
    return f"「{term}」在 AO3 上的{kind}：\n" + "\n".join(f"- {n}" for n in names)


@mcp.tool()
def get_work(work_id: str) -> str:
    """看一篇作品的标签和数据（不读正文）。

    work_id: 作品链接（…/works/4701869）或纯数字。
    """
    try:
        wid = ao3.work_id_of(work_id)
        meta = ao3.parse_work_meta(wid, ao3.get(f"/works/{wid}", {"view_adult": "true"}))
    except ao3.Ao3Unavailable as exc:
        return f"看不了：{exc}"

    lines = [f"《{meta['title']}》 — {_join(meta['authors'], ', ')}"]
    bits = [f"{meta['words']:,} 字" if meta["words"] else "", meta["chapters"],
            "完结" if meta["complete"] else "连载中" if meta["chapters"] else "",
            f"{meta['kudos']:,} kudos" if meta["kudos"] else "",
            f"{meta['bookmarks']:,} 收藏" if meta["bookmarks"] else "",
            f"{meta['hits']:,} 浏览" if meta["hits"] else ""]
    lines.append(" · ".join(b for b in bits if b))
    for label, key in (("圈子", "fandoms"), ("CP", "relationships"), ("角色", "characters"),
                       ("分级", "rating"), ("警告", "warnings"), ("标签", "tags")):
        value = meta.get(key)
        if isinstance(value, list) and value:
            lines.append(f"{label}：{_join(value)}")
        elif isinstance(value, str) and value:
            lines.append(f"{label}：{value}")
    if meta["language"]:
        lines.append(f"语言：{meta['language']}")
    if meta["published"] or meta["updated"]:
        lines.append(f"发布：{meta['published'] or '?'} ｜ 更新：{meta['updated'] or '?'}")
    if meta["summary"]:
        lines.append("摘要：" + meta["summary"])
    lines.append(meta["url"])
    lines.append(f"（读正文：get_work_text(work_id=\"{wid}\")）")
    return "\n".join(lines)


@mcp.tool()
def get_work_text(work_id: str, part: int = 1) -> str:
    """读一篇 AO3 同人文的正文。

    work_id: 作品链接（…/works/4701869）或纯数字。
    part: 第几段。长文按约 12,000 字切段，第一次不用传；返回的抬头写着还有几段。
    """
    try:
        wid = ao3.work_id_of(work_id)
        title, author, body = ao3.parse_work(ao3.get(f"/works/{wid}", {"view_adult": "true"}))
    except ao3.Ao3Unavailable as exc:
        return f"读不到：{exc}"
    except Exception as exc:  # noqa: BLE001
        return f"读不到：解析页面出错（{type(exc).__name__}），AO3 的页面结构可能变了"

    parts = _split(body)
    try:
        n = int(part or 1)
    except (TypeError, ValueError):
        n = 1
    n = min(max(1, n), len(parts))

    head = f"《{title}》" + (f" — {author}" if author else "")
    head += f"\n{len(body):,} 字 · 第 {n}/{len(parts)} 段"
    if n < len(parts):
        head += f"\n（接着读：get_work_text(work_id=\"{wid}\", part={n + 1})）"
    return f"{head}\n\n{parts[n - 1]}"


# --------------------------------------------------------------------- 跑起来
def http_app(path: str = "/mcp"):
    """给「想把它挂进自己进程」的用法：返回 ASGI app（自带 lifespan）。

        app = FastAPI(lifespan=ao3_reader.http_app().lifespan)
        app.mount("/ao3", ao3_reader.http_app())
    """
    app = mcp.http_app(path=path, json_response=True, stateless_http=True)
    token = os.environ.get("AO3_TOKEN")
    if token:
        # 隧道/公网部署才需要：没密码谁都能调，等于拿你的 IP 去打 AO3。
        # /health 放行，定时器不带密码也能保温；stdio 模式不走这里。
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.responses import JSONResponse

        class _Bearer(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                if request.url.path == "/health":
                    return await call_next(request)
                if request.headers.get("authorization") != f"Bearer {token}":
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                return await call_next(request)

        app.add_middleware(_Bearer)
    return app


def _http_port() -> Optional[int]:
    """HTTP 端口：--http N 优先，其次云端注入的 $PORT；都没有 = None（走 stdio）。"""
    if "--http" in sys.argv:
        i = sys.argv.index("--http")
        rest = sys.argv[i + 1:] if len(sys.argv) > i + 1 else []
        if rest and rest[0].isdigit():
            return int(rest[0])
        return int(os.environ.get("PORT", "8080"))
    if os.environ.get("PORT"):
        return int(os.environ["PORT"])
    return None


if __name__ == "__main__":
    port = _http_port()
    if port is None:
        mcp.run()  # stdio
    else:
        # stateless + json_response：没有会话要维持，一个 POST 进去、一个 JSON 出来 ——
        # 客户端缓存的 session id 不会因为重启/冷启动变成永久 404。
        # 云端（Render）必须 bind 0.0.0.0，只听 127.0.0.1 外面连不进来；本地仍只听本机。
        host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
        if os.environ.get("AO3_TOKEN"):
            # 带鉴权时走自己起的 app（mcp.run 不会挂我们加的 middleware）
            import uvicorn
            uvicorn.run(http_app(), host=host, port=port, log_level="warning")
        else:
            mcp.run(transport="http", host=host, port=port,
                    stateless_http=True, json_response=True)
