# -*- coding: utf-8 -*-
"""解析器 + 工具的离线测试（不出网）。"""
import asyncio

import pytest

import server as ao3_mcp

WORK_PAGE = """<!doctype html><html><body>
<h2 class="title heading">Test Work</h2>
<h3 class="byline heading"><a rel="author" href="/users/ann">Ann Writer</a></h3>
<div id="chapters" role="complementary">
  <div class="chapter" id="chapter-1">
    <div class="chapter preface group"><h3 class="title">The Beginning</h3></div>
    <div class="notes module"><h3 class="landmark heading">Notes</h3>
      <blockquote class="userstuff"><p>作者的话不该当正文</p></blockquote></div>
    <div class="userstuff module">
      <h3 class="landmark heading">Chapter Text</h3>
      <p>第一个自然段。哈利把魔杖收进袖子里，假装自己没事。</p>
      <p>第二个自然段。<br/>这里有个换行。</p>
    </div>
    <div class="end notes module"><blockquote class="userstuff"><p>结尾的话也不该当正文</p></blockquote></div>
  </div>
  <div class="chapter" id="chapter-2">
    <div class="chapter preface group"><h3 class="title">The End</h3></div>
    <div class="userstuff module">
      <h3 class="landmark heading">Chapter Text</h3>
      <p>最后一章。</p>
    </div>
  </div>
</div>
</body></html>"""

SINGLE_CHAPTER_PAGE = """<!doctype html><html><body>
<h2 class="title heading">One Shot</h2>
<h3 class="byline heading"><a rel="author" href="/users/b">B</a></h3>
<div id="chapters" role="complementary">
  <div class="userstuff module"><h3 class="landmark heading">Chapter Text</h3>
  <p>单章作品没有 div.chapter 这一层，正文直接挂在 div#chapters 下面。</p></div>
</div>
</body></html>"""


def test_multi_chapter_page_yields_both_chapters_and_titles():
    title, author, body = ao3_mcp.parse_work(WORK_PAGE)
    assert title == "Test Work" and author == "Ann Writer"
    assert "## The Beginning" in body and "## The End" in body
    assert "第一个自然段" in body and "最后一章" in body


def test_single_chapter_page_is_not_empty():
    """单章作品：解析出 0 字会被当成「这篇没正文」。"""
    title, _, body = ao3_mcp.parse_work(SINGLE_CHAPTER_PAGE)
    assert title == "One Shot"
    assert "单章作品没有 div.chapter" in body


def test_notes_and_landmark_headings_are_not_body():
    _, _, body = ao3_mcp.parse_work(WORK_PAGE)
    assert "作者的话不该当正文" not in body
    assert "结尾的话也不该当正文" not in body
    assert "Chapter Text" not in body


def test_paragraphs_stay_apart():
    _, _, body = ao3_mcp.parse_work(WORK_PAGE)
    assert "第一个自然段。哈利把魔杖收进袖子里，假装自己没事。\n" in body


def test_empty_page_says_so_instead_of_returning_nothing():
    with pytest.raises(ao3_mcp.Ao3Unavailable):
        ao3_mcp.parse_work("<html><body><p>nothing here</p></body></html>")


@pytest.mark.parametrize("given", [
    "4701869",
    "https://archiveofourown.org/works/4701869",
    "https://archiveofourown.org/works/4701869/chapters/1",
])
def test_work_id_from_id_or_link(given):
    assert ao3_mcp._work_id(given) == "4701869"


def test_work_id_rejects_nonsense():
    with pytest.raises(ao3_mcp.Ao3Unavailable):
        ao3_mcp._work_id("see that fic everyone talks about")


def test_split_keeps_every_part_under_the_limit_and_loses_nothing():
    body = "\n\n".join(f"第{i}段。" + "字" * 500 for i in range(60))
    parts = ao3_mcp._split(body, size=1200)
    assert all(len(p) <= 1200 for p in parts)
    assert "".join(parts).replace("\n", "") == body.replace("\n", "")


def test_read_tool_reports_a_blocked_page_in_plain_words(monkeypatch):
    def boom(*a, **k):
        raise ao3_mcp.Ao3Unavailable("AO3 这会儿把请求挡了（HTTP 418）")

    monkeypatch.setattr(ao3_mcp, "_get", boom)
    out = ao3_mcp.ao3_read("4701869")
    assert out.startswith("读不到：") and "418" in out


def test_read_tool_gives_part_navigation(monkeypatch):
    long_body = "\n\n".join("段落" * 500 for _ in range(20))     # 20,000 字 = 不止一段
    monkeypatch.setattr(ao3_mcp, "_get",
                        lambda *a, **k: WORK_PAGE.replace("第一个自然段。", long_body))
    monkeypatch.setattr(ao3_mcp, "_cache", {})
    out = ao3_mcp.ao3_read("https://archiveofourown.org/works/4701869")
    assert "第 1/" in out
    assert 'ao3_read(work="4701869", part=2)' in out


def test_second_call_reuses_the_cache(monkeypatch):
    calls = []

    def fake_get(path, params=None):
        calls.append(path)
        return SINGLE_CHAPTER_PAGE

    monkeypatch.setattr(ao3_mcp, "_get", fake_get)
    monkeypatch.setattr(ao3_mcp, "_cache", {})
    ao3_mcp.ao3_read("1")
    ao3_mcp.ao3_read("1")
    assert len(calls) == 1


def test_the_server_exposes_exactly_one_tool():
    tools = asyncio.run(ao3_mcp.mcp.list_tools())
    assert [t.name for t in tools] == ["ao3_read"]
    assert "AO3" in (tools[0].description or "")
