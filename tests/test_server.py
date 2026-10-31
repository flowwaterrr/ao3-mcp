# -*- coding: utf-8 -*-
"""解析器 + 参数拼装的离线单元测试（不出网）。"""
import pytest

import ao3
import server as srv

WORK_PAGE = """<!doctype html><html><body>
<h2 class="title heading">Test Work</h2>
<h3 class="byline heading"><a rel="author" href="/users/ann">Ann Writer</a></h3>
<dl class="tags">
  <dt>Rating:</dt><dd class="rating tags"><a class="tag" href="#">General Audiences</a></dd>
  <dt>Archive Warning:</dt><dd class="warning tags"><a class="tag" href="#">No Archive Warnings Apply</a></dd>
  <dt>Fandom:</dt><dd class="fandom tags"><a class="tag" href="#">Harry Potter - J. K. Rowling</a></dd>
  <dt>Relationship:</dt><dd class="relationship tags"><a class="tag" href="#">A/B</a></dd>
  <dt>Character:</dt><dd class="character tags"><a class="tag" href="#">A</a></dd>
  <dt>Additional Tags:</dt><dd class="freeform tags"><a class="tag" href="#">Fluff</a></dd>
</dl>
<div class="summary module"><blockquote class="userstuff"><p>摘要第一段。</p><p>摘要第二段。</p></blockquote></div>
<dl class="stats">
  <dd class="language">English</dd>
  <dd class="published">12 Oct 2026</dd><dd class="status">20 Oct 2026</dd>
  <dd class="words">1,234</dd><dd class="chapters">3/3</dd>
  <dd class="kudos">500</dd><dd class="bookmarks">12</dd><dd class="hits">9,000</dd>
</dl>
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

SEARCH_PAGE = """<!doctype html><html><body>
<h3 class="heading">42 Found</h3>
<ol class="work index group">
<li class="work blurb group" role="article" id="work_4701869">
  <div class="header module">
    <h4 class="heading"><a href="/works/4701869">Test Work</a> by
      <a rel="author" href="/users/ann">Ann Writer</a></h4>
    <h5 class="fandoms heading"><a class="tag" href="/tags/hp">Harry Potter - J. K. Rowling</a></h5>
    <ul class="required-tags">
      <li><span class="rating general" title="General Audiences">G</span></li>
      <li><span class="category gen" title="Gen">Gen</span></li>
    </ul>
  </div>
  <h6 class="landmark heading">Tags</h6>
  <ul class="tags commas">
    <li class="warnings"><a class="tag" href="#">No Archive Warnings Apply</a></li>
    <li class="relationships"><a class="tag" href="#">A/B</a></li>
    <li class="characters"><a class="tag" href="#">A</a></li>
    <li class="freeforms"><a class="tag" href="#">Fluff</a></li>
  </ul>
  <blockquote class="userstuff summary"><p>摘要正文。</p></blockquote>
  <p class="datetime">12 Oct 2026</p>
  <dl class="stats">
    <dd class="language">English</dd><dd class="words">1,234</dd><dd class="chapters">3/3</dd>
    <dd class="kudos">500</dd><dd class="bookmarks">12</dd><dd class="hits">9,000</dd>
  </dl>
</li>
<li class="work blurb group" role="article" id="work_4701870">
  <div class="header module">
    <h4 class="heading"><a href="/works/4701870">Second Work</a> by
      <a rel="author" href="/users/b">B</a></h4>
    <h5 class="fandoms heading"><a class="tag" href="/tags/hp">Harry Potter - J. K. Rowling</a></h5>
  </div>
  <p class="datetime">01 Sep 2026</p>
  <dl class="stats">
    <dd class="words">20,000</dd><dd class="chapters">2/5</dd>
    <dd class="kudos">50</dd><dd class="hits">800</dd>
  </dl>
</li>
</ol></body></html>"""


# ------------------------------------------------------------------ 正文解析
def test_multi_chapter_page_yields_both_chapters_and_titles():
    title, author, body = ao3.parse_work(WORK_PAGE)
    assert title == "Test Work" and author == "Ann Writer"
    assert "## The Beginning" in body and "## The End" in body
    assert "第一个自然段" in body and "最后一章" in body


def test_single_chapter_page_is_not_empty():
    """单章作品：解析出 0 字会被当成「这篇没正文」。"""
    title, _, body = ao3.parse_work(SINGLE_CHAPTER_PAGE)
    assert title == "One Shot"
    assert "单章作品没有 div.chapter" in body


def test_notes_and_landmark_headings_are_not_body():
    _, _, body = ao3.parse_work(WORK_PAGE)
    assert "作者的话不该当正文" not in body
    assert "结尾的话也不该当正文" not in body
    assert "Chapter Text" not in body


def test_paragraphs_stay_apart():
    _, _, body = ao3.parse_work(WORK_PAGE)
    assert "第一个自然段。哈利把魔杖收进袖子里，假装自己没事。\n" in body


def test_empty_page_says_so_instead_of_returning_nothing():
    with pytest.raises(ao3.Ao3Unavailable):
        ao3.parse_work("<html><body><p>nothing here</p></body></html>")


# ------------------------------------------------------------ 作品号 / 参数
@pytest.mark.parametrize("given", [
    "4701869",
    "https://archiveofourown.org/works/4701869",
    "https://archiveofourown.org/works/4701869/chapters/1",
])
def test_work_id_from_id_or_link(given):
    assert ao3.work_id_of(given) == "4701869"


def test_work_id_rejects_junk():
    with pytest.raises(ao3.Ao3Unavailable):
        ao3.work_id_of("随便什么")


def test_search_params_translate_human_filters():
    pairs = ao3.search_params(tags="Fluff", complete_only=True, sort_by="kudos",
                              categories="gen,m/m", page=2)
    d = dict(pairs)
    assert d["work_search[freeform_names]"] == "Fluff"
    assert d["work_search[complete]"] == "T"
    assert d["work_search[sort_column]"] == "kudos_count"   # AO3 的列名不是 "kudos"
    assert ("work_search[category_ids][]", "21") in pairs   # 多选要重复键
    assert ("work_search[category_ids][]", "23") in pairs
    assert ("page", "2") in pairs


def test_search_params_map_ratings():
    assert dict(ao3.search_params(rating="explicit"))["work_search[rating_ids]"] == "18"


# ---------------------------------------------------------------- 搜索页解析
def test_search_page_yields_total_and_two_works():
    works, total = ao3.parse_search_page(SEARCH_PAGE)
    assert total == 42 and len(works) == 2


def test_blurb_fields():
    works, _ = ao3.parse_search_page(SEARCH_PAGE)
    w = works[0]
    assert w["work_id"] == "4701869" and w["title"] == "Test Work"
    assert w["authors"] == ["Ann Writer"]
    assert w["fandoms"] == ["Harry Potter - J. K. Rowling"]
    assert w["relationships"] == ["A/B"] and w["tags"] == ["Fluff"]
    assert w["rating"] == "General Audiences"
    assert w["words"] == 1234 and w["kudos"] == 500
    assert w["complete"] is True
    assert works[1]["complete"] is False and works[1]["words"] == 20000


# ------------------------------------------------------------ 作品页元数据
def test_work_meta_parses_tags_stats_and_multiline_summary():
    meta = ao3.parse_work_meta("4701869", WORK_PAGE)
    assert meta["title"] == "Test Work" and meta["authors"] == ["Ann Writer"]
    assert meta["rating"] == "General Audiences"
    assert meta["fandoms"] == ["Harry Potter - J. K. Rowling"]
    assert meta["relationships"] == ["A/B"] and meta["tags"] == ["Fluff"]
    assert meta["language"] == "English"
    assert meta["words"] == 1234 and meta["kudos"] == 500
    assert meta["complete"] is True
    # 简介有两段，不能被第一个 </p> 截断
    assert "摘要第一段" in meta["summary"] and "摘要第二段" in meta["summary"]


# ---------------------------------------------------------------- 工具层
def test_split_keeps_every_character():
    body = "\n\n".join(f"第{i}段。" + "字" * 100 for i in range(400))
    parts = srv._split(body, size=5000)
    assert len(parts) > 1
    assert "".join(parts).replace("\n\n", "") == body.replace("\n\n", "")


def test_four_tools_are_registered():
    import asyncio
    tools = asyncio.run(srv.mcp.list_tools())
    assert {t.name for t in tools} == {"search_works", "find_tags", "get_work", "get_work_text"}
