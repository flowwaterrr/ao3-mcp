# -*- coding: utf-8 -*-
"""拿真实结构的页面回放，验证搜索页 / 作品页解析器（不联网）。

`tests/fixtures/` 里的两份 HTML **全是编的**：作者名、标题、标签、正文没有一句来自
真实作品。它们的价值只在于 DOM 骨架和 AO3 一致：

- `search_sample.html` —— 结果页。3 张卡片，抬头写 "3 Found"。
  卡片的层级是 `li.work.blurb` → `h4.heading` 包 `a[href=/works/数字]` 和
  `a[rel=author]`，标签在 `ul.tags` 的 `li.warnings/relationships/characters/freeforms`
  里，统计在 `dl.stats` 的 `dd.words` 这类 class 上。
- `work_sample.html` —— 作品页。`dl.work.meta.group` 下每个类别一个
  `dd.rating.tags` 之类，值是一串 `a.tag`；正文在 `div#chapters` 里的 `div.userstuff`。

为什么单独一套：`test_server.py` 那套也是手写的，只是更短。这两份多覆盖两个上一版
踩过的坑 —— 标签块外层 `dl` 的 class 是 `work meta group`（不是 `tags`），靠 dl 判断
会让整块标签落空；一个 `dd` 里有多条 `a.tag` 时必须逐条收，收成一大串就是错的。

（仓库曾经放的是从 AO3 存下来的真实页面。那些是别人的作品正文和别人的用户名，
不能随代码一起开源，已全部换成这里的手写数据。）
"""
import pathlib

import ao3

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


# ------------------------------------------------------------ 搜索结果页
def test_search_page_finds_every_result():
    works, total = ao3.parse_search_page(_load("search_sample.html"))
    assert total == 3
    assert len(works) == 3             # 少一张就是解析漏了


def test_search_page_leaves_no_field_empty():
    works, _ = ao3.parse_search_page(_load("search_sample.html"))
    for key in ("work_id", "title", "authors", "fandoms", "words", "kudos", "chapters", "rating"):
        empty = [w["work_id"] or w["title"] for w in works if not w[key]]
        assert not empty, f"这些条目的 {key} 是空的：{empty[:3]}"


def test_search_page_fields_match_the_markup():
    works, _ = ao3.parse_search_page(_load("search_sample.html"))
    top = works[0]
    assert top["work_id"] == "1001"
    assert top["title"] == "A Sample Work Title"
    assert top["authors"] == ["SampleAuthor"]
    assert top["fandoms"] == ["Sample Fandom", "Other Fandom"]
    assert top["words"] == 1234 and top["kudos"] == 345
    assert top["chapters"] == "2/2" and top["complete"] is True
    assert "Time Travel" in top["tags"]
    assert top["rating"] == "General Audiences"        # 图标格的全名在 title 属性里
    assert top["summary"].startswith("This is a synthetic summary")


def test_unfinished_work_is_not_marked_complete():
    works, _ = ao3.parse_search_page(_load("search_sample.html"))
    second = works[1]
    assert second["chapters"] == "1/?" and second["complete"] is False


# ------------------------------------------------------------ 作品页
def test_work_page_metadata():
    meta = ao3.parse_work_meta("1001", _load("work_sample.html"))
    assert meta["title"] == "A Sample Work Title"
    assert meta["authors"] == ["SampleAuthor"]
    assert meta["rating"] == "General Audiences"
    assert meta["language"] == "English"
    assert meta["words"] == 1234 and meta["kudos"] == 345
    assert meta["hits"] == 7890 and meta["bookmarks"] == 6
    assert meta["chapters"] == "2/2" and meta["complete"] is True
    assert meta["published"] == "2015-09-01"
    assert meta["summary"].startswith("This is a synthetic summary")


def test_work_page_tag_blocks():
    meta = ao3.parse_work_meta("1001", _load("work_sample.html"))
    assert meta["fandoms"] == ["Sample Fandom"]
    assert meta["warnings"] == ["No Archive Warnings Apply"]
    # 一个 dd 里有多个 <a class="tag">：必须逐条收，收成一大串就是错的
    assert len(meta["relationships"]) == 5
    assert meta["relationships"][0] == "A & B"
    assert len(meta["characters"]) == 14
    assert "Time Travel" in meta["tags"] and len(meta["tags"]) == 9


def test_work_page_body():
    title, author, body = ao3.parse_work(_load("work_sample.html"))
    assert title == "A Sample Work Title" and author == "SampleAuthor"
    assert body.startswith("## Chapter 1")
    assert "The first synthetic paragraph" in body
    # 作品页上的抬头/标签块/统计块不能混进正文
    assert "1234" not in body and "Work Header" not in body
    assert "Author notes must not be treated as body text" not in body
    assert "End notes must not be treated as body text" not in body
