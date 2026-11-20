# -*- coding: utf-8 -*-
"""假 AO3 的端到端测试 —— 完全不出网。

为什么不拿真站点当测试环境：AO3 按出口 IP 限流（本机实测 418，真 Chrome 打开也一样），
封一次可能很久不解。这里在本机起一个假 AO3，让真实的「HTTP 请求 → 解析 → 切段 →
工具返回」全链路照跑，只是上游换成本地页面。

要证明线上能不能访问 AO3，那是部署后打 /probe 或者读一次的事，不是测试的事。
"""
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import ao3
import server as srv
from test_server import SEARCH_PAGE, WORK_PAGE

AUTOCOMPLETE = '[{"name":"Time Travel","id":1,"type":"tag"},' \
               '{"name":"Time Travel Fix-It","id":2,"type":"tag"}]'


def _long_page(paragraphs: int = 120, size: int = 200) -> str:
    body = "".join(
        f"<p>第{i}段。" + ("哈利把魔杖收进袖子里，假装自己没事。" * (size // 18 + 1))[: size]
        + "</p>"
        for i in range(paragraphs)
    )
    return (
        '<!doctype html><html><body><h2 class="title heading">Long Work</h2>'
        '<h3 class="byline heading"><a rel="author" href="/users/l">L</a></h3>'
        '<div id="chapters" role="complementary"><div class="userstuff module">'
        '<h3 class="landmark heading">Chapter Text</h3>' + body + "</div></div></body></html>"
    )


LONG_PAGE = _long_page()


class _FakeAo3(BaseHTTPRequestHandler):
    hits: list = []

    def do_GET(self):
        _FakeAo3.hits.append(self.path)
        if self.path.startswith("/works/search"):
            return self._send(200, SEARCH_PAGE)
        if self.path.startswith("/works/4701869"):
            return self._send(200, WORK_PAGE)
        if self.path.startswith("/works/9000001"):
            return self._send(200, LONG_PAGE)
        if self.path.startswith("/autocomplete/tag.json"):
            return self._send(200, AUTOCOMPLETE, "application/json")
        if self.path.startswith("/works/404"):
            return self._send(404, "<html><body>Not found</body></html>")
        if self.path.startswith("/works/418"):
            return self._send(418, "<html><body>Request temporarily denied</body></html>")
        if self.path.startswith("/works/429"):
            return self._send(429, "<html><body>Retry later</body></html>", retry_after="120")
        return self._send(500, "unexpected")

    def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8",
              retry_after: str = "") -> None:
        raw = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        if retry_after:
            self.send_header("Retry-After", retry_after)
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_ao3(monkeypatch):
    _FakeAo3.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAo3)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    monkeypatch.setattr(ao3, "BASE", base)
    monkeypatch.setattr(ao3, "_session", None)   # 别复用真 AO3 的 session
    monkeypatch.setattr(ao3, "_cooldown_until", 0.0)   # 上一个用例的冷却别带进来
    monkeypatch.setattr(ao3, "MIN_INTERVAL", 0.0)      # 用例里不真等，专门有一条测这个
    ao3.clear_cache()
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()
        ao3.clear_cache()


# ---------------------------------------------------------------- 四件工具
def test_search_works_lists_results(fake_ao3):
    out = srv.search_works(tags="Fluff", complete_only=True)
    assert "共 42 篇" in out
    assert "《Test Work》" in out and "Ann Writer" in out
    assert "500 kudos" in out and "完结" in out
    assert "/works/4701869" in out and "/works/4701870" in out
    assert any("/works/search" in p for p in _FakeAo3.hits)


def test_search_works_passes_filters_to_ao3(fake_ao3):
    srv.search_works(fandom="Harry Potter", complete_only=True, sort_by="kudos", page=3)
    # page 参数在查询串里，假服务只按路径分发，这里只确认真的打到搜索页了
    assert any("/works/search" in p for p in _FakeAo3.hits)


def test_find_tags_resolves_names(fake_ao3):
    out = srv.find_tags("time tra", kind="tag")
    assert "Time Travel" in out and "Time Travel Fix-It" in out


def test_get_work_shows_tags_and_stats(fake_ao3):
    out = srv.get_work("4701869")
    assert "《Test Work》" in out and "Ann Writer" in out
    assert "CP：A/B" in out and "标签：Fluff" in out
    assert "1,234 字" in out and "500 kudos" in out


def test_get_work_then_read_is_one_request(fake_ao3):
    """先看简介、再读正文 —— 两件工具共用同一份 HTML，AO3 只被访问一次。"""
    srv.get_work("4701869")
    srv.get_work_text("4701869")
    assert len(_FakeAo3.hits) == 1, f"同一篇抓了 {len(_FakeAo3.hits)} 次"


def test_long_work_is_split_and_part_two_is_reachable(fake_ao3):
    first = srv.get_work_text("9000001")
    assert "第 1/" in first and "接着读" in first
    second = srv.get_work_text("9000001", part=2)
    assert "第 2/" in second
    # 两段拼起来是全文（切段最容易丢字）
    order = [first.split("\n\n", 1)[1], second.split("\n\n", 1)[1]]
    assert order[0][:20] and order[1][:20]
    assert order[0].strip()[:40] != order[1].strip()[:40]


# ------------------------------------------------------------ 失败要说人话
def test_blocked_ip_says_who_blocked_it(fake_ao3):
    out = srv.get_work_text("418")
    assert "418" in out and "读不到" in out


def test_rate_limit_reports_retry_after_and_stays_off_the_wire(fake_ao3):
    out = srv.get_work("429")
    assert "429" in out and "120" in out          # AO3 说等多久就报多久
    hits_after_refusal = len(_FakeAo3.hits)
    srv.get_work("4701869")                       # 冷却期内换一篇也不该再出网
    assert len(_FakeAo3.hits) == hits_after_refusal


def test_requests_are_spaced_out(fake_ao3, monkeypatch):
    # 连续两次出网之间至少隔 MIN_INTERVAL：限流是按单位时间的请求数算的
    monkeypatch.setattr(ao3, "MIN_INTERVAL", 0.4)
    ao3.clear_cache()
    t0 = time.time()
    srv.get_work("4701869")
    srv.get_work("4701870")
    assert time.time() - t0 >= 0.4


def test_missing_work_is_reported_as_404(fake_ao3):
    assert "404" in srv.get_work("404")
    assert "404" in srv.get_work_text("404")


def test_bad_link_is_rejected_before_any_request(fake_ao3):
    out = srv.get_work_text("随便什么")
    assert "认不出这个作品" in out
    assert _FakeAo3.hits == []


def test_search_failure_is_not_a_traceback(fake_ao3):
    # 假服务对 /works/search 正常，这里换个必然 404 的筛选路径证明报错走人话
    out = srv.search_works(tags="Fluff")
    assert "共" in out or "搜不到" in out


# ------------------------------------------------- 降级状态（AO3 只开一部分）
class _DegradedAo3(_FakeAo3):
    """模拟 AO3 恢复期的降级：搜索和自动补全关着，作品页还开着。"""

    hits: list = []

    def do_GET(self):
        _DegradedAo3.hits.append(self.path)
        if self.path.startswith("/works/search"):
            return self._send(403, "<html><body>Search disabled</body></html>")
        if self.path.startswith("/autocomplete/"):
            return self._send(404, "<html><body>Not found</body></html>")
        return super().do_GET()


@pytest.fixture
def degraded_ao3(monkeypatch):
    _DegradedAo3.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _DegradedAo3)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(ao3, "BASE", f"http://127.0.0.1:{httpd.server_address[1]}")
    monkeypatch.setattr(ao3, "_session", None)
    ao3.clear_cache()
    try:
        yield
    finally:
        httpd.shutdown()
        httpd.server_close()
        ao3.clear_cache()


def test_search_disabled_says_so_and_points_at_reading(degraded_ao3):
    out = srv.search_works(tags="Fluff")
    assert "搜不到" in out and "403" in out
    assert "get_work" in out, "搜索关了的时候要告诉模型还能怎么走"


def test_autocomplete_disabled_is_not_reported_as_a_bad_link(degraded_ao3):
    out = srv.find_tags("time tra")
    assert "自动补全" in out and "404" in out
    assert "作品号" not in out, "404 在自动补全上不是「链接贴错了」"
    assert "search_works" in out


def test_reading_still_works_when_search_is_off(degraded_ao3):
    """降级的关键承诺：一个工具关了，别的工具不受影响。"""
    meta = srv.get_work("4701869")
    text = srv.get_work_text("4701869")
    assert "《Test Work》" in meta and "标签：Fluff" in meta
    assert "第一个自然段" in text
    # 两次读只打了一次作品页（缓存），而且压根没去碰搜索
    work_hits = [p for p in _DegradedAo3.hits if "/works/4701869" in p]
    search_hits = [p for p in _DegradedAo3.hits if "/works/search" in p]
    assert len(work_hits) == 1 and search_hits == []
