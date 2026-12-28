"""Basic tests for the pure-logic parts of crap2feed.py.

Covers date parsing/formatting, XML escaping, __NEXT_DATA__ scoring, JSON
index conversion (public blog index, EDS sheet, Obsidian Publish), and
anchor/Atom-feed generation, plus how failed feeds are handled (with fetch()
replaced by a fake). fetch() itself is out of scope since it'd need mocked HTTP.
"""

import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests
from bs4 import BeautifulSoup

from crap2feed import (
    CACHE_FILENAME,
    CURRENT_FEED,
    INDEX_STRATEGY_ANCHORS,
    FeedHandler,
    FeedServer,
    ServeConfig,
    build_atom,
    check_url,
    eds_date_to_str,
    eds_index_urls,
    eds_sheet_to_articles,
    find_nextdata_post_lists,
    load_cache,
    main,
    nextdata_item_to_article,
    obsidian_cache_to_articles,
    output_filename,
    parse_date,
    parse_html,
    parse_markdown_metadata,
    parse_obsidian_siteinfo,
    public_blog_index_items_to_articles,
    score_nextdata_post_list,
    scrape_index_anchors,
    scrape_index_anchors_relaxed,
    scrape_index_article_cards,
    title_from_url,
    to_rfc3339,
    write_feeds,
    xml_escape,
)

NOW_TOLERANCE_SECONDS = 5
EXPECTED_POST_COUNT = 2


class TestParseDate:
    """Tests for parse_date()."""

    def test_empty_string_returns_none(self) -> None:
        """An empty string has no date to parse."""
        assert parse_date("") is None

    def test_unrecognized_format_returns_none(self) -> None:
        """A string matching none of DATE_FORMATS is rejected."""
        assert parse_date("not a date") is None

    def test_iso8601_with_z_suffix(self) -> None:
        """A trailing Z is treated as UTC."""
        dt = parse_date("2026-07-20T12:00:00Z")
        assert dt == datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)

    def test_iso8601_with_offset(self) -> None:
        """A +00:00 offset is normalized before parsing."""
        dt = parse_date("2026-07-20T12:00:00+00:00")
        assert dt == datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)

    def test_date_only(self) -> None:
        """A bare YYYY-MM-DD date defaults to midnight UTC."""
        dt = parse_date("2026-07-20")
        assert dt == datetime(2026, 7, 20, 0, 0, 0, tzinfo=UTC)

    def test_long_month_name(self) -> None:
        """'July 20, 2026' matches the '%B %d, %Y' format."""
        dt = parse_date("July 20, 2026")
        assert dt == datetime(2026, 7, 20, 0, 0, 0, tzinfo=UTC)

    def test_month_and_year_only(self) -> None:
        """'July 2026' matches the '%B %Y' format, defaulting to the 1st."""
        dt = parse_date("July 2026")
        assert dt == datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC)


class TestToRfc3339:
    """Tests for to_rfc3339()."""

    def test_none_defaults_to_now(self) -> None:
        """A None datetime is formatted as roughly the current time."""
        result = to_rfc3339(None)
        assert result.endswith("Z")
        parsed = datetime.fromisoformat(result)
        assert abs((datetime.now(UTC) - parsed).total_seconds()) < NOW_TOLERANCE_SECONDS

    def test_utc_datetime_uses_z_suffix(self) -> None:
        """A UTC datetime is rendered with a Z suffix, not +00:00."""
        dt = datetime(2026, 7, 20, 12, 0, 0, tzinfo=UTC)
        assert to_rfc3339(dt) == "2026-07-20T12:00:00Z"


class TestXmlEscape:
    """Tests for xml_escape()."""

    def test_escapes_special_characters(self) -> None:
        """The five XML-significant characters are all escaped."""
        assert (
            xml_escape("<a> & \"b\" 'c'")
            == "&lt;a&gt; &amp; &quot;b&quot; &apos;c&apos;"
        )

    def test_strips_illegal_control_characters(self) -> None:
        """XML 1.0-illegal control characters are stripped, not escaped."""
        assert xml_escape("hello\x00\x1fworld") == "helloworld"

    def test_leaves_plain_text_untouched(self) -> None:
        """Ordinary text passes through unchanged."""
        assert xml_escape("plain text") == "plain text"


class TestOutputFilename:
    """Tests for output_filename()."""

    def test_explicit_output_is_respected(self) -> None:
        """An explicitly configured output filename wins over derivation."""
        assert (
            output_filename({"name": "My Blog", "output": "custom.xml"}) == "custom.xml"
        )

    def test_derives_slug_from_name(self) -> None:
        """Without an explicit output, the filename is slugified from the name."""
        assert (
            output_filename({"name": "Pillar Security Blog"})
            == "pillar-security-blog.xml"
        )

    def test_derivation_strips_non_alphanumeric(self) -> None:
        """Punctuation collapses into single hyphens, trimmed at the edges."""
        assert output_filename({"name": "  A & B!! "}) == "a-b.xml"


class TestNextdataPostLists:
    """Tests for find_nextdata_post_lists() and score_nextdata_post_list()."""

    def test_finds_list_with_title_and_link_keys(self) -> None:
        """A list of dicts with a title-like and link-like key is a candidate."""
        data = {
            "props": {
                "posts": [
                    {"title": "First", "slug": "first"},
                    {"title": "Second", "slug": "second"},
                ]
            }
        }
        candidates = find_nextdata_post_lists(data)
        assert len(candidates) == 1
        assert len(candidates[0]) == EXPECTED_POST_COUNT

    def test_ignores_list_without_link_key(self) -> None:
        """A list missing a link-like key is not treated as a post list."""
        data = {"tags": [{"title": "News"}, {"title": "Security"}]}
        assert find_nextdata_post_lists(data) == []

    def test_ignores_empty_or_non_dict_lists(self) -> None:
        """Empty lists and lists of non-dicts are skipped."""
        assert find_nextdata_post_lists({"a": [], "b": [1, 2, 3]}) == []

    def test_score_prefers_list_with_date_and_description(self) -> None:
        """A shorter list with date/description keys can outscore a longer one without."""
        plain = [
            {"title": "A", "slug": "a"},
            {"title": "B", "slug": "b"},
            {"title": "C", "slug": "c"},
        ]
        rich = [{"title": "A", "slug": "a", "date": "2026-01-01", "excerpt": "..."}]
        assert score_nextdata_post_list(rich) > score_nextdata_post_list(plain)


class TestNextdataItemToArticle:
    """Tests for nextdata_item_to_article()."""

    def test_builds_article_from_relative_link(self) -> None:
        """A relative slug is resolved against the blog URL."""
        item = {"title": "Hello World", "slug": "hello-world", "date": "2026-01-01"}
        article = nextdata_item_to_article(
            item, "https://example.com/blog", "example.com"
        )
        assert article == {
            "url": "https://example.com/blog/hello-world",
            "title": "Hello World",
            "date_str": "2026-01-01",
        }

    def test_rejects_off_host_link(self) -> None:
        """A link resolving to a different host than the blog is refused."""
        item = {"title": "Hello", "url": "https://evil.example/x"}
        assert (
            nextdata_item_to_article(item, "https://example.com/blog", "example.com")
            is None
        )

    def test_missing_title_or_link_returns_none(self) -> None:
        """An item without both a title and a link key is not a valid article."""
        assert (
            nextdata_item_to_article(
                {"title": "Only Title"}, "https://example.com", "example.com"
            )
            is None
        )
        assert (
            nextdata_item_to_article(
                {"slug": "only-slug"}, "https://example.com", "example.com"
            )
            is None
        )


class TestScrapeIndexAnchors:
    """Tests for scrape_index_anchors()."""

    def test_finds_article_links_under_blog_path(self) -> None:
        """Links under the blog's own path, with a long-enough slug, are collected."""
        html = """
        <html><body>
          <a href="/blog/a-real-article-slug">A real article slug and title</a>
          <a href="/blog/tag/">Tag</a>
          <a href="https://other.example/blog/x-article-slug">Off host</a>
          <a href="/about">About</a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        articles = scrape_index_anchors("https://example.com/blog", soup)
        assert list(articles) == ["https://example.com/blog/a-real-article-slug"]
        assert articles["https://example.com/blog/a-real-article-slug"]["title"] == (
            "A real article slug and title"
        )

    def test_card_anchor_uses_heading_text_as_title(self) -> None:
        """A whole card wrapped in <a> yields its heading, not category/read-time/CTA text."""
        html = """
        <html><body>
          <a href="/blog/managing-knx-risks-in-retail-bms">
            <div>Blog <span>/</span> 8 min read</div>
            <h2>Managing KNX Risks in Retail BMS</h2>
            <span>Read More</span>
          </a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        articles = scrape_index_anchors("https://example.com/blog", soup)
        url = "https://example.com/blog/managing-knx-risks-in-retail-bms"
        assert articles[url]["title"] == "Managing KNX Risks in Retail BMS"

    def test_skips_short_slugs(self) -> None:
        """Slugs shorter than MIN_SLUG_LENGTH are assumed to be category pages."""
        html = '<html><body><a href="/blog/ab">ab</a></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        assert scrape_index_anchors("https://example.com/blog", soup) == {}

    def test_skips_deeply_nested_paths(self) -> None:
        """Links more than one path segment below the blog path are skipped."""
        html = '<html><body><a href="/blog/2026/01/some-article">Some article</a></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        assert scrape_index_anchors("https://example.com/blog", soup) == {}


class TestScrapeIndexAnchorsRelaxed:
    """Tests for scrape_index_anchors_relaxed()."""

    def test_finds_articles_under_a_sibling_path(self) -> None:
        """Articles living under a path other than the index's own are grouped and kept."""
        html = """
        <html><body>
          <a href="/blogs/a-real-article-slug">A real article slug</a>
          <a href="/blogs/another-real-slug">Another real slug</a>
          <a href="/blogs/a-third-real-slug">A third real slug</a>
          <a href="/about">About</a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        articles = scrape_index_anchors_relaxed("https://example.com/blog", soup)
        assert {a["url"] for a in articles} == {
            "https://example.com/blogs/a-real-article-slug",
            "https://example.com/blogs/another-real-slug",
            "https://example.com/blogs/a-third-real-slug",
        }

    def test_ignores_off_host_links(self) -> None:
        """Links to a different host are never candidates, even inside the winning group."""
        html = """
        <html><body>
          <a href="/blogs/a-real-article-slug">A real article slug</a>
          <a href="/blogs/another-real-slug">Another real slug</a>
          <a href="/blogs/a-third-real-slug">A third real slug</a>
          <a href="https://evil.example/blogs/off-host-slug">Off host</a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        articles = scrape_index_anchors_relaxed("https://example.com/blog", soup)
        assert all(a["url"].startswith("https://example.com/") for a in articles)

    def test_requires_a_minimum_group_size(self) -> None:
        """A couple of stray same-segment links isn't enough to look like a post index."""
        html = """
        <html><body>
          <a href="/other/a-real-article-slug">A real article slug</a>
          <a href="/other/another-real-slug">Another real slug</a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        assert scrape_index_anchors_relaxed("https://example.com/blog", soup) == []

    def test_ignores_the_index_page_itself(self) -> None:
        """A self-link back to the index page is never a candidate."""
        html = """
        <html><body>
          <a href="/blog">Blog</a>
          <a href="/blogs/a-real-article-slug">A real article slug</a>
          <a href="/blogs/another-real-slug">Another real slug</a>
          <a href="/blogs/a-third-real-slug">A third real slug</a>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        articles = scrape_index_anchors_relaxed("https://example.com/blog", soup)
        assert "https://example.com/blog" not in {a["url"] for a in articles}


class TestScrapeIndexArticleCards:
    """Tests for scrape_index_article_cards()."""

    NTOP_LIKE_HTML = """
    <html><body>
      <nav><a href="../tag/some-long-tag/">some long tag</a></nav>
      <section class="feed">
        <article class="entry"><div class="txt">
          <p class="meta"><time datetime="2026-11-07T16:54:27">Nov 7, 2026</time></p>
          <h2><a href="../detecting-a-cve-using-ndpi/">Detecting a CVE using nDPI</a></h2>
          <p class="chips"><a href="../category/ndpi/">nDPI</a></p>
        </div></article>
        <article class="entry"><div class="txt">
          <p class="meta">Oct 20, 2026</p>
          <h2><a href="../how-we-redesigned-search/?utm=x">How we redesigned search</a></h2>
        </div></article>
        <article class="entry"><h2><a href="https://evil.example/off-host-post/">Off host</a></h2></article>
        <article class="entry"><p>No heading link here</p></article>
      </section>
    </body></html>
    """

    def test_takes_heading_links_from_article_cards(self) -> None:
        """Each card yields its heading link, resolved against the index, ignoring chips and off-host links."""
        soup = BeautifulSoup(self.NTOP_LIKE_HTML, "html.parser")
        articles = scrape_index_article_cards("https://www.ntop.org/blog/", soup)
        assert articles == [
            {
                "url": "https://www.ntop.org/detecting-a-cve-using-ndpi/",
                "title": "Detecting a CVE using nDPI",
                "date_str": "2026-11-07T16:54:27",
            },
            {
                "url": "https://www.ntop.org/how-we-redesigned-search/",
                "title": "How we redesigned search",
                "date_str": "Oct 20, 2026",
            },
        ]

    def test_requires_more_than_one_card(self) -> None:
        """A page with a single <article> (e.g. an article page) is not a post index."""
        html = '<html><body><article><h1><a href="/a-post/">A post</a></h1></article></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        assert scrape_index_article_cards("https://example.com/blog/", soup) == []


class TestPublicBlogIndexItemsToArticles:
    """Tests for conventional public blog-index conversion."""

    def test_keeps_only_black_lotus_articles(self) -> None:
        """Only complete entries bearing Lumen's Black Lotus category are kept."""
        data = [
            {
                "title": "A botnet report",
                "description": "Research summary",
                "url": "/en-us/a-botnet-report",
                "blogPublishedDate": "July 24, 2026",
                "categories": ["blog-and-news:categories/black-lotus-lab"],
            },
            {
                "title": "Other Lumen post",
                "url": "/en-us/other-post",
                "categories": ["blog-and-news:categories/topics/cloud-computing"],
            },
        ]
        assert public_blog_index_items_to_articles(
            "https://www.lumen.com/blog-and-news/en-us/black-lotus-labs", data
        ) == [
            {
                "url": "https://www.lumen.com/blog/en-us/a-botnet-report",
                "title": "A botnet report",
                "date_str": "July 24, 2026",
                "description": "Research summary",
            }
        ]

    def test_rejects_invalid_payload_and_paths(self) -> None:
        """Unexpected JSON shapes and non-blog paths do not become fetch targets."""
        url = "https://www.lumen.com/blog-and-news/en-us/black-lotus-labs"
        assert public_blog_index_items_to_articles(url, {}) == []
        assert (
            public_blog_index_items_to_articles(
                url,
                [
                    {
                        "title": "Off-site",
                        "url": "https://evil.example/post",
                        "categories": ["blog-and-news:categories/black-lotus-lab"],
                    }
                ],
            )
            == []
        )

    def test_uses_all_articles_when_page_has_no_matching_category(self) -> None:
        """A general blog page can consume an unfiltered index."""
        data = [
            {
                "title": "A post",
                "url": "/blog/a-post",
                "blogPublishedDate": "August 24, 2026",
            }
        ]
        assert public_blog_index_items_to_articles(
            "https://example.com/blog", data
        ) == [
            {
                "url": "https://example.com/blog/a-post",
                "title": "A post",
                "date_str": "August 24, 2026",
            }
        ]


UID = "7dd65db78f0b0c2838d11f774a01b76c"
SITEINFO = {"uid": UID, "host": "publish-01.obsidian.md", "customurl": "", "slug": ""}


def _siteinfo_soup(info: str) -> BeautifulSoup:
    """Wrap a siteInfo JSON literal in an Obsidian Publish-style app shell."""
    return BeautifulSoup(
        f"<html><head><script>window.siteInfo={info};\n(function(){{}})();</script>"
        "</head><body></body></html>",
        "html.parser",
    )


class TestParseObsidianSiteinfo:
    """Tests for parse_obsidian_siteinfo()."""

    def test_extracts_uid_and_host(self) -> None:
        """A well-formed siteInfo blob yields its uid, host and custom URL."""
        soup = _siteinfo_soup(
            f'{{"uid":"{UID}","host":"publish-01.obsidian.md","slug":null,'
            '"customurl":"chomp.ie"}'
        )
        assert parse_obsidian_siteinfo(soup) == {
            "uid": UID,
            "host": "publish-01.obsidian.md",
            "customurl": "chomp.ie",
            "slug": "",
        }

    def test_rejects_non_obsidian_host(self) -> None:
        """An untrusted page can't steer fetches to an arbitrary host."""
        for host in ("169.254.169.254", "publish-01.obsidian.md.evil.example"):
            soup = _siteinfo_soup(f'{{"uid":"{UID}","host":"{host}"}}')
            assert parse_obsidian_siteinfo(soup) == {}

    def test_rejects_malformed_uid_and_missing_blob(self) -> None:
        """Bad uids and pages without siteInfo produce nothing."""
        soup = _siteinfo_soup('{"uid":"../x","host":"publish-01.obsidian.md"}')
        assert parse_obsidian_siteinfo(soup) == {}
        assert parse_obsidian_siteinfo(BeautifulSoup("<p>hi</p>", "html.parser")) == {}


class TestObsidianCacheToArticles:
    """Tests for obsidian_cache_to_articles()."""

    def test_keeps_notes_in_index_folder_with_encoded_urls(self) -> None:
        """Only .md notes under the index folder are kept, with Publish-style URLs."""
        data = {
            "Home.md": {},
            "favicon.ico": None,
            "Blog Posts/img/shot.png": None,
            "Blog Posts/Patch Tuesday -> Pwning (afd.sys).md": {},
            "Blog Posts/Older.md": {"frontmatter": {"date": "2021-07-29"}},
        }
        articles = obsidian_cache_to_articles(
            "https://chomp.ie/Blog+Posts/", SITEINFO, data
        )
        assert articles == [
            {
                "url": "https://chomp.ie/Blog+Posts/Patch+Tuesday+-%3E+Pwning+%28afd.sys%29",
                "title": "Patch Tuesday -> Pwning (afd.sys)",
                "date_str": "",
                "markdown_url": f"https://publish-01.obsidian.md/access/{UID}/"
                "Blog%20Posts/Patch%20Tuesday%20-%3E%20Pwning%20%28afd.sys%29.md",
            },
            {
                "url": "https://chomp.ie/Blog+Posts/Older",
                "title": "Older",
                "date_str": "2021-07-29",
                "markdown_url": f"https://publish-01.obsidian.md/access/{UID}/"
                "Blog%20Posts/Older.md",
            },
        ]

    def test_custom_url_with_path_prefix(self) -> None:
        """A site mounted below a path on its custom domain keeps that prefix."""
        info = {**SITEINFO, "customurl": "obsidian.md/help"}
        articles = obsidian_cache_to_articles(
            "https://obsidian.md/help/Publish/", info, {"Publish/Setup.md": {}}
        )
        assert [a["url"] for a in articles] == [
            "https://obsidian.md/help/Publish/Setup"
        ]

    def test_rejects_non_dict_payload(self) -> None:
        """Unexpected JSON shapes produce no articles."""
        assert obsidian_cache_to_articles("https://chomp.ie/", SITEINFO, []) == []


class TestParseMarkdownMetadata:
    """Tests for parse_markdown_metadata()."""

    def test_date_line_and_first_paragraph(self) -> None:
        """A 'Date Published' line gives the date; the first prose block the description."""
        md = (
            "<p><sub><i>Original Date Published: July 29, 2021</i></sub></p>\n\n"
            "![[banner.png]]\n\n# Heading\n\n"
            "This post covers **io_uring** and [an exploit](https://example.com) "
            "for local privilege escalation, written up by @malware_owl in detail.\n"
        )
        assert parse_markdown_metadata(md) == {
            "title": "",
            "description": "This post covers io_uring and an exploit for local "
            "privilege escalation, written up by @malware_owl in detail.",
            "date": "July 29, 2021",
        }

    def test_frontmatter_wins(self) -> None:
        """YAML frontmatter title/description/date are used when present."""
        md = "---\ntitle: A Post\ndescription: Short.\ndate: 2024-05-01\n---\nBody text.\n"
        assert parse_markdown_metadata(md) == {
            "title": "A Post",
            "description": "Short.",
            "date": "2024-05-01",
        }

    def test_short_note_falls_back_to_first_block(self) -> None:
        """A short link-out note still gets a description and no invented date."""
        meta = parse_markdown_metadata("Blog post here: https://example.com/post\n")
        assert meta["description"] == "Blog post here: https://example.com/post"
        assert meta["date"] == ""


class TestTitleFromUrl:
    """Tests for title_from_url()."""

    def test_decodes_pluses_and_percent_escapes(self) -> None:
        """Obsidian Publish-style slugs turn back into the note's filename."""
        assert (
            title_from_url(
                "https://chomp.ie/Blog+Posts/Patch+Tuesday+-%3E+Pwning+%28afd.sys%29"
            )
            == "Patch Tuesday -> Pwning (afd.sys)"
        )


class TestBuildAtom:
    """Tests for build_atom()."""

    def test_produces_well_formed_entries(self) -> None:
        """Each article becomes an <entry> with escaped title/link/content."""
        articles = [
            {
                "url": "https://example.com/blog/a",
                "title": "Hello & <World>",
                "description": "A description",
                "date": "2026-07-20",
            }
        ]
        xml = build_atom("My Feed", "https://example.com/blog", articles)
        assert "<title>My Feed</title>" in xml
        assert "Hello &amp; &lt;World&gt;" in xml
        assert '<link href="https://example.com/blog/a"/>' in xml
        assert "<updated>2026-07-20T00:00:00Z</updated>" in xml

    def test_empty_article_list_still_produces_valid_feed_shell(self) -> None:
        """A feed with no articles is still a well-formed (empty) Atom document."""
        xml = build_atom("Empty Feed", "https://example.com/blog", [])
        assert '<feed xmlns="http://www.w3.org/2005/Atom">' in xml
        assert "<entry>" not in xml

    def test_missing_title_falls_back_to_untitled(self) -> None:
        """An article with no title renders as 'Untitled' rather than empty."""
        xml = build_atom(
            "Feed", "https://example.com", [{"url": "https://example.com/a"}]
        )
        assert "<title>Untitled</title>" in xml


EDS_EPOCH = 1793232000  # 2026-10-29T00:00:00Z


class TestEdsSheetIndex:
    """Tests for the AEM Edge Delivery Services sheet-index helpers."""

    def test_index_urls_use_first_path_segment_then_query_index(self) -> None:
        """A section blog checks /<section>-index.json before /query-index.json."""
        assert eds_index_urls("https://www.infoblox.com/blog/") == [
            "https://www.infoblox.com/blog-index.json",
            "https://www.infoblox.com/query-index.json",
        ]
        assert eds_index_urls("https://example.com") == [
            "https://example.com/query-index.json"
        ]
        assert eds_index_urls("ftp://example.com/blog") == []

    def test_date_conversion(self) -> None:
        """Epoch seconds (int or digit string) become ISO dates; junk is dropped."""
        assert eds_date_to_str(EDS_EPOCH) == "2026-10-29T00:00:00+00:00"
        assert eds_date_to_str(str(EDS_EPOCH)) == "2026-10-29T00:00:00+00:00"
        assert eds_date_to_str("July 20, 2026") == "July 20, 2026"
        assert eds_date_to_str(0) == ""
        assert eds_date_to_str(True) == ""
        assert eds_date_to_str(None) == ""
        assert eds_date_to_str(10**20) == ""

    def test_sheet_rows_become_trusted_dated_articles(self) -> None:
        """Rows under the blog path become articles carrying the index date."""
        data = {
            ":type": "sheet",
            "data": [
                {
                    "path": "/blog/threat-intelligence/2026/10/a-post",
                    "title": " A post ",
                    "description": "Summary",
                    "publishedDate": EDS_EPOCH,
                    "lastModified": EDS_EPOCH + 999,
                },
                {"path": "/blog/company/undated-post", "title": "Undated"},
            ],
        }
        assert eds_sheet_to_articles("https://www.infoblox.com/blog", data) == [
            {
                "url": "https://www.infoblox.com/blog/threat-intelligence/2026/10/a-post",
                "title": "A post",
                "date_str": "2026-10-29T00:00:00+00:00",
                "trust_index_date": "1",
                "description": "Summary",
            },
            {
                "url": "https://www.infoblox.com/blog/company/undated-post",
                "title": "Undated",
                "date_str": "",
            },
        ]

    def test_rejects_bad_shapes_off_path_and_off_host_rows(self) -> None:
        """Untrusted sheet JSON can't add pages outside the blog or off-host."""
        url = "https://www.infoblox.com/blog"
        assert eds_sheet_to_articles(url, []) == []
        assert eds_sheet_to_articles(url, {"data": "nope"}) == []
        rows = [
            {"path": "/products/thing", "title": "Not a post"},
            {"path": "/blog", "title": "The index itself"},
            {"path": "/blogs/sibling", "title": "Sibling path"},
            {"path": "//evil.example/blog/x", "title": "Protocol-relative"},
            {"path": "/blog/no-title"},
            "not a dict",
        ]
        assert eds_sheet_to_articles(url, {"data": rows}) == []


# pytest resets warning filters per test, so crap2feed's import-time
# filterwarnings() doesn't apply here; re-apply it for this test.
@pytest.mark.filterwarnings("ignore::bs4.XMLParsedAsHTMLWarning")
def test_parse_html_logs_feed_and_url_for_xml(caplog: pytest.LogCaptureFixture) -> None:
    """XML served where HTML was expected is logged with feed name, URL, and root."""
    xml = b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'
    token = CURRENT_FEED.set("Example")
    try:
        with caplog.at_level(logging.WARNING, logger="crap2feed"):
            parse_html(xml, "https://example.com/blog/")
    finally:
        CURRENT_FEED.reset(token)
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "[Example] https://example.com/blog/" in msg
    assert "<rss>" in msg
    assert "RSS/Atom" in msg


def test_parse_html_quiet_for_html(caplog: pytest.LogCaptureFixture) -> None:
    """Ordinary HTML (including XHTML with an XML declaration) logs nothing."""
    with caplog.at_level(logging.WARNING, logger="crap2feed"):
        parse_html("<html><body><p>hi</p></body></html>", "https://example.com/")
        parse_html(
            '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"></html>',
            "https://example.com/x",
        )
    assert not caplog.records


def test_check_url_prints_index_strategy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--check names the strategy that found the articles, even the default one."""
    article = {
        "url": "https://example.com/blog/post",
        "title": "A post",
        "date_str": "",
    }
    monkeypatch.setattr(
        "crap2feed.scrape_index",
        lambda *_args, **_kwargs: ([article], INDEX_STRATEGY_ANCHORS),
    )
    monkeypatch.setattr(
        "crap2feed.fetch_article_metadata", lambda _article: {"title": "A post"}
    )

    check_url("https://example.com/blog/")

    assert "Index strategy: anchors" in capsys.readouterr().out


GOOD_FEED = {"name": "Good", "url": "https://good.example/blog", "output": "good.xml"}
DEAD_FEED = {"name": "Dead", "url": "https://dead.example/blog", "output": "dead.xml"}
ARTICLE_URL = "https://good.example/blog/first-post"
HTTP_OK = 200
HTTP_BAD_GATEWAY = 502


class FakeSite:
    """Stand-in for fetch(): serves `pages`, and 404s for any other URL."""

    def __init__(self) -> None:
        """Start with a working index and article page for GOOD_FEED."""
        self.requested: list[str] = []
        self.pages = {
            GOOD_FEED["url"]: '<a href="/blog/first-post">The very first post</a>',
            ARTICLE_URL: "<title>The very first post, in full</title>",
        }

    def fetch(self, url: str) -> BeautifulSoup:
        """Return the page at `url` or raise like a real 404 does."""
        self.requested.append(url)
        if url not in self.pages:
            raise requests.HTTPError(f"404 Client Error: Not Found for url: {url}")
        return BeautifulSoup(self.pages[url], "html.parser")


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> FakeSite:
    """Replace fetch() with a FakeSite and drop the politeness delay."""
    fake = FakeSite()
    monkeypatch.setattr("crap2feed.fetch", fake.fetch)
    monkeypatch.setattr("crap2feed.DELAY", 0)
    return fake


@pytest.mark.usefixtures("site")
def test_write_feeds_keeps_old_file_when_index_fails(tmp_path: Path) -> None:
    """A dead index leaves the output and its copy alone; other feeds still run."""
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    for directory in (tmp_path, copy_dir):
        (directory / "dead.xml").write_text("last good feed")

    failed = write_feeds([DEAD_FEED, GOOD_FEED], tmp_path, copy_dir, 20)

    assert failed == ["Dead"]
    for directory in (tmp_path, copy_dir):
        assert (directory / "dead.xml").read_text() == "last good feed"
        assert ARTICLE_URL in (directory / "good.xml").read_text()


@pytest.mark.usefixtures("site")
def test_main_exits_nonzero_when_a_feed_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """main() exits 1 and names the failed feed."""
    config = {
        "settings": {"output_dir": str(tmp_path)},
        "feeds": [dict(DEAD_FEED), dict(GOOD_FEED)],
    }
    monkeypatch.setattr("crap2feed.load_config", lambda _path: config)
    monkeypatch.setattr("sys.argv", ["crap2feed"])

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 1
    assert "1 of 2 feed(s) failed: Dead" in caplog.text


def test_failed_article_fetch_is_retried_next_run(
    site: FakeSite, tmp_path: Path
) -> None:
    """A failed article stays in the feed but isn't cached until it succeeds."""
    article_html = site.pages.pop(ARTICLE_URL)
    assert write_feeds([GOOD_FEED], tmp_path, None, 20) == []
    assert ARTICLE_URL in (tmp_path / "good.xml").read_text()
    assert ARTICLE_URL not in load_cache(tmp_path / CACHE_FILENAME)["Good"]

    site.pages[ARTICLE_URL] = article_html
    write_feeds([GOOD_FEED], tmp_path, None, 20)
    assert "The very first post, in full" in (tmp_path / "good.xml").read_text()
    assert ARTICLE_URL in load_cache(tmp_path / CACHE_FILENAME)["Good"]


@pytest.fixture
def server(tmp_path: Path) -> Iterator[FeedServer]:
    """Run a FeedServer for both feeds on a free localhost port."""
    config = ServeConfig(
        output_dir=tmp_path,
        cache_path=tmp_path / CACHE_FILENAME,
        max_items=20,
        ttl=900,
        host="127.0.0.1",
        port=0,
    )
    feed_server = FeedServer([GOOD_FEED, DEAD_FEED], config, FeedHandler)
    thread = threading.Thread(target=feed_server.serve_forever)
    thread.start()
    yield feed_server
    feed_server.shutdown()
    thread.join()
    feed_server.server_close()


def test_serve_returns_502_and_waits_before_retrying(
    site: FakeSite, server: FeedServer
) -> None:
    """A dead feed gets a 502, is retried once per TTL, and can recover."""
    base = f"http://127.0.0.1:{server.server_address[1]}"
    with requests.Session() as client:
        client.trust_env = False  # Never send localhost requests to a proxy.
        assert client.get(f"{base}/good.xml", timeout=5).status_code == HTTP_OK
        for _ in range(2):
            r = client.get(f"{base}/dead.xml", timeout=5)
            assert r.status_code == HTTP_BAD_GATEWAY
        assert site.requested.count(DEAD_FEED["url"]) == 1

        site.pages[DEAD_FEED["url"]] = '<a href="/blog/back-again">We are back</a>'
        server.failed_at["dead.xml"] -= server.ttl
        assert client.get(f"{base}/dead.xml", timeout=5).status_code == HTTP_OK
