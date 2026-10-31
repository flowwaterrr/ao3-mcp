# -*- coding: utf-8 -*-
"""模拟 AO3 的端到端测试 —— 完全不出网。

为什么不用真 AO3 测：它按出口 IP 限流（实测本机 418 Request temporarily denied，
真 Chrome 打开也一样）。这种事封一次可能就不解了，所以验证一律走这里：
本机架一个假 AO3，让 server.py 走真实的「HTTP 请求 → 解析 → 切段 → 工具返回」全链路。

    假 AO3 (127.0.0.1:随机端口) ← requests ← server._get → parse_work → ao3_read

页面结构跟 test_server.py 里那份一样（照真页面的 DOM 写的），所以它能抓到的错
也会在这里现形：解析不到正文、笔记混进正文、切段丢字、缓存没生效。
"""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import server as ao3_mcp

try:  # pytest 会把 tests/ 放进 sys.path，同目录直接 import
    from test_server import WORK_PAGE
except ImportError:  # pragma: no cover
    from .test_server import WORK_PAGE


def _long_page(paragraphs: int = 120, size: int = 200) -> str:
    """一篇长文：每段 size 字，总长超过 PART_CHARS，必然被切成多段。"""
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
    hits: list = []          # 每个请求的 path，用来证明缓存真的少抓了一次

    def do_GET(self):
        _FakeAo3.hits.append(self.path)
        if self.path.startswith("/works/4701869"):
            return self._send(200, WORK_PAGE)
        if self.path.startswith("/works/9000001"):
            return self._send(200, LONG_PAGE)
        if self.path.startswith("/works/404"):
            return self._send(404, "<html><body>Not found</body></html>")
        if self.path.startswith("/works/418"):
            return self._send(418, "<html><body>Request temporarily denied</body></html>")
        return self._send(500, "unexpected")

    def _send(self, code: int, html: str) -> None:
        raw = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):  # 别把每个请求打到测试输出里
        pass


@pytest.fixture
def fake_ao3(monkeypatch):
    _FakeAo3.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeAo3)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    # 把服务指向假 AO3；session 和缓存都清干净，别带着上一次的
    monkeypatch.setattr(ao3_mcp, "AO3", base)
    monkeypatch.setattr(ao3_mcp, "_session", None)
    ao3_mcp._cache.clear()
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()
        ao3_mcp._cache.clear()


def test_tool_reads_a_work_through_real_http(fake_ao3):
    out = ao3_mcp.ao3_read("https://archiveofourown.org/works/4701869")
    assert "《Test Work》" in out and "Ann Writer" in out
    assert "## The Beginning" in out and "最后一章" in out
    assert "作者的话不该当正文" not in out
    # 真发过一次 HTTP（证明不是绕过网络层的纯解析测试）
    assert any("/works/4701869" in p for p in _FakeAo3.hits)


def test_long_work_is_split_and_part_two_is_reachable(fake_ao3):
    first = ao3_mcp.ao3_read("9000001")
    assert "第 1/" in first and "接着读" in first
    second = ao3_mcp.ao3_read("9000001", part=2)
    assert "第 2/" in second
    # 两段拼起来是全文，没丢字（切段最容易出的错）
    body = ao3_mcp._cache["9000001"][3]
    assert first.split("\n\n", 1)[1].strip() in body


def test_second_read_comes_from_cache_not_ao3(fake_ao3):
    ao3_mcp.ao3_read("4701869")
    ao3_mcp.ao3_read("4701869", part=2)
    ao3_mcp.ao3_read("4701869")
    assert len(_FakeAo3.hits) == 1, f"缓存没生效，抓了 {len(_FakeAo3.hits)} 次"


def test_blocked_ip_says_who_blocked_it(fake_ao3):
    out = ao3_mcp.ao3_read("418")
    assert "418" in out and "读不到" in out


def test_missing_work_is_reported_as_404(fake_ao3):
    out = ao3_mcp.ao3_read("404")
    assert "404" in out
