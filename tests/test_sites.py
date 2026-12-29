"""Tests for what happens above the network layer.

Covers choosing and remembering an index strategy, reading article metadata,
and loading the config and cache. Only the lowest-level download function is
replaced, so everything between it and the output is the real code. The
download itself is tested in test_fetch.py.
"""

import json
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import requests

from crap2feed import (
    CACHE_FILENAME,
    CACHE_META_KEY,
    EXAMPLE_CONFIG,
    HONEST_USER_AGENT,
    INDEX_STRATEGY_ANCHORS,
    INDEX_STRATEGY_ANCHORS_RELAXED,
    INDEX_STRATEGY_ARTICLE_CARDS,
    INDEX_STRATEGY_EDS_SHEET,
    INDEX_STRATEGY_NEXTDATA,
    INDEX_STRATEGY_OBSIDIAN,
    INDEX_STRATEGY_PUBLIC_JSON,
    PARAGRAPH_EXCERPT_LENGTH,
    SESSION,
    FlareSolverrState,
    get_article_metadata,
    load_cache,
    load_config,
    main,
    save_cache,
    save_flaresolverr_hosts,
    scrape_index,
    seed_flaresolverr_hosts,
    write_feeds,
)

HOST = "https://site.example"
BLOG = f"{HOST}/blog"
PUBLIC_JSON = f"{HOST}/bin/blog/blog-index.json"
EDS_SHEET = f"{HOST}/blog-index.json"
EDS_FALLBACK = f"{HOST}/query-index.json"
OBSIDIAN_UID = "0123456789abcdef0123456789abcdef"
OBSIDIAN_CACHE = f"https://publish-01.obsidian.md/cache/{OBSIDIAN_UID}"
OBSIDIAN_NOTE = f"https://publish-01.obsidian.md/access/{OBSIDIAN_UID}/blog/A%20note.md"
ARTICLE = f"{BLOG}/some-article"

EMPTY_PAGE = "<p>Nothing here</p>"
ANCHORS_PAGE = '<a href="/blog/from-anchors">Found through anchors</a>'
NEXTDATA_PAGE = (
    '<script id="__NEXT_DATA__" type="application/json">'
    '{"posts": [{"title": "Found through JSON", "slug": "from-nextdata"}]}'
    "</script>"
)
CARDS_PAGE = "".join(
    f'<article><h2><a href="/{slug}/">Found through cards</a></h2></article>'
    for slug in ("from-cards", "another-card")
)
RELAXED_PAGE = "".join(
    f'<a href="/blogs/{slug}">Found through relaxed anchors</a>'
    for slug in ("from-relaxed", "second-post", "third-post")
)
OBSIDIAN_PAGE = (
    "<script>window.siteInfo = "
    f'{{"uid": "{OBSIDIAN_UID}", "host": "publish-01.obsidian.md"}};</script>'
)
PUBLIC_JSON_DATA = json.dumps([{"title": "Public", "url": "/blog/from-public"}])
EDS_DATA = json.dumps(
    {
        "data": [
            {"title": "Sheet", "path": "/blog/from-eds", "publishedDate": "1767225600"}
        ]
    }
)


class FakeWeb:
    """The whole internet: serves `pages` and 404s for everything else."""

    def __init__(self) -> None:
        """Start with no pages at all."""
        self.pages: dict[str, str] = {}
        self.requested: list[str] = []

    def download(self, url: str) -> bytes:
        """Return the content at `url` or raise like a real 404 does."""
        self.requested.append(url)
        if url not in self.pages:
            raise requests.HTTPError(f"404 Client Error: Not Found for url: {url}")
        return self.pages[url].encode()


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> FakeWeb:
    """Replace all downloads with a FakeWeb and drop the politeness delay."""
    fake = FakeWeb()
    monkeypatch.setattr("crap2feed._fetch_direct_bytes", fake.download)
    monkeypatch.setattr("crap2feed.DELAY", 0)
    return fake


class Site(NamedTuple):
    """A kind of site, and what crap2feed should make of it."""

    strategy: str
    pages: dict[str, str]
    first_article: str
    first_run: list[str]  # URLs requested when the strategy isn't known yet
    later_runs: list[str]  # URLs requested once it is


SITES = [
    Site(
        INDEX_STRATEGY_ANCHORS,
        {BLOG: ANCHORS_PAGE},
        f"{BLOG}/from-anchors",
        [BLOG],
        [BLOG],
    ),
    Site(
        INDEX_STRATEGY_NEXTDATA,
        {BLOG: NEXTDATA_PAGE},
        f"{BLOG}/from-nextdata",
        [BLOG],
        [BLOG],
    ),
    Site(
        INDEX_STRATEGY_ARTICLE_CARDS,
        {BLOG: CARDS_PAGE},
        f"{HOST}/from-cards/",
        [BLOG],
        [BLOG],
    ),
    Site(
        INDEX_STRATEGY_ANCHORS_RELAXED,
        {BLOG: RELAXED_PAGE},
        f"{HOST}/blogs/from-relaxed",
        [BLOG],
        [BLOG],
    ),
    Site(
        INDEX_STRATEGY_OBSIDIAN,
        {BLOG: OBSIDIAN_PAGE, OBSIDIAN_CACHE: '{"blog/A note.md": {}}'},
        f"{BLOG}/A+note",
        [BLOG, OBSIDIAN_CACHE],
        [BLOG, OBSIDIAN_CACHE],
    ),
    Site(
        INDEX_STRATEGY_PUBLIC_JSON,
        {BLOG: EMPTY_PAGE, PUBLIC_JSON: PUBLIC_JSON_DATA},
        f"{BLOG}/from-public",
        [BLOG, PUBLIC_JSON],
        [PUBLIC_JSON],
    ),
    Site(
        INDEX_STRATEGY_EDS_SHEET,
        {BLOG: EMPTY_PAGE, EDS_SHEET: EDS_DATA},
        f"{BLOG}/from-eds",
        [BLOG, PUBLIC_JSON, EDS_SHEET],
        [EDS_SHEET],
    ),
]


class TestStrategyChoice:
    """Tests for the order strategies are tried in, and for remembering them."""

    @pytest.mark.parametrize("site", SITES, ids=[site.strategy for site in SITES])
    def test_each_kind_of_site(self, web: FakeWeb, site: Site) -> None:
        """The right strategy is found, and remembering it saves requests."""
        web.pages = site.pages
        for known, expected in (
            (None, site.first_run),
            (site.strategy, site.later_runs),
        ):
            web.requested.clear()
            articles, used = scrape_index(BLOG, known_strategy=known)
            assert used == site.strategy
            assert articles[0]["url"] == site.first_article
            assert web.requested == expected

    def test_default_order_and_known_strategy_priority(self, web: FakeWeb) -> None:
        """When several strategies would work, the known one wins, then the order."""
        web.pages = {
            BLOG: ANCHORS_PAGE + NEXTDATA_PAGE + CARDS_PAGE,
            PUBLIC_JSON: PUBLIC_JSON_DATA,
        }
        assert scrape_index(BLOG)[1] == INDEX_STRATEGY_ANCHORS
        for known in (
            INDEX_STRATEGY_NEXTDATA,
            INDEX_STRATEGY_ARTICLE_CARDS,
            INDEX_STRATEGY_PUBLIC_JSON,
        ):
            assert scrape_index(BLOG, known_strategy=known)[1] == known

    def test_site_that_changed_layout_is_probed_again(self, web: FakeWeb) -> None:
        """A remembered strategy that stops working isn't a dead end."""
        web.pages = {BLOG: ANCHORS_PAGE}
        for known in (INDEX_STRATEGY_PUBLIC_JSON, INDEX_STRATEGY_NEXTDATA):
            assert scrape_index(BLOG, known_strategy=known)[1] == INDEX_STRATEGY_ANCHORS

    def test_no_url_is_requested_twice(self, web: FakeWeb) -> None:
        """If nothing works, a known JSON strategy isn't tried a second time."""
        web.pages = {BLOG: EMPTY_PAGE}
        result = scrape_index(BLOG, known_strategy=INDEX_STRATEGY_EDS_SHEET)
        assert result == ([], "")
        assert web.requested == [EDS_SHEET, EDS_FALLBACK, BLOG, PUBLIC_JSON]

    def test_unreachable_index_stops_probing(self, web: FakeWeb) -> None:
        """A dead index page isn't followed by guesses at other URLs."""
        assert scrape_index(BLOG) == ([], "")
        assert web.requested == [BLOG]

    def test_newest_first_and_capped(self, web: FakeWeb) -> None:
        """Articles are sorted by date before the cap; undated ones come last."""
        dates = {"undated": "", "oldest": "2024-01-01", "newest": "2026-01-01"}
        posts = [
            {"title": name, "slug": name, "date": date}
            for name, date in {**dates, "middle": "2025-01-01"}.items()
        ]
        web.pages = {
            BLOG: f'<script id="__NEXT_DATA__">{json.dumps({"p": posts})}</script>'
        }
        names = [a["title"] for a in scrape_index(BLOG)[0]]
        assert names == ["newest", "middle", "oldest", "undated"]
        names = [a["title"] for a in scrape_index(BLOG, max_items=2)[0]]
        assert names == ["newest", "middle"]


FEED = {"name": "Site", "url": BLOG, "output": "site.xml"}


class TestWholeRun:
    """Tests running write_feeds() from index page to file."""

    def test_second_run_only_fetches_the_known_index(
        self, web: FakeWeb, tmp_path: Path
    ) -> None:
        """The strategy and the articles are both remembered on disk."""
        web.pages = {
            BLOG: EMPTY_PAGE,
            EDS_SHEET: EDS_DATA,
            f"{BLOG}/from-eds": "<title>Sheet</title>",
        }
        assert write_feeds([FEED], tmp_path, None, 20) == []
        cache = load_cache(tmp_path / CACHE_FILENAME)
        assert cache["Site"][CACHE_META_KEY] == {
            "index_strategy": INDEX_STRATEGY_EDS_SHEET
        }
        first_xml = (tmp_path / "site.xml").read_text()

        web.requested.clear()
        assert write_feeds([FEED], tmp_path, None, 20) == []
        assert web.requested == [EDS_SHEET]
        entries = first_xml[first_xml.index("<entry>") :]
        assert entries in (tmp_path / "site.xml").read_text()

    def test_eds_index_date_beats_republish_date(
        self, web: FakeWeb, tmp_path: Path
    ) -> None:
        """An EDS article page only knows when it was last republished."""
        web.pages = {
            BLOG: EMPTY_PAGE,
            EDS_SHEET: EDS_DATA,
            f"{BLOG}/from-eds": (
                '<meta property="article:published_time" content="2026-12-01">'
            ),
        }
        write_feeds([FEED], tmp_path, None, 20)
        xml = (tmp_path / "site.xml").read_text()
        assert "<published>2026-01-01T00:00:00Z</published>" in xml

    def test_article_page_improves_on_the_index(
        self, web: FakeWeb, tmp_path: Path
    ) -> None:
        """Date, description and image come from the article page."""
        web.pages = {
            BLOG: ANCHORS_PAGE,
            f"{BLOG}/from-anchors": (
                '<meta property="article:published_time" content="2026-12-01">'
                '<meta property="og:description" content="From the page">'
                '<meta property="og:image" content="https://site.example/a.png">'
            ),
        }
        write_feeds([FEED], tmp_path, None, 20)
        xml = (tmp_path / "site.xml").read_text()
        assert "<published>2026-12-01T00:00:00Z</published>" in xml
        assert "From the page" in xml
        assert 'href="https://site.example/a.png" type="image/png"' in xml

    def test_obsidian_note_is_read_from_markdown(
        self, web: FakeWeb, tmp_path: Path
    ) -> None:
        """The article page is an empty shell, so it must not be fetched."""
        web.pages = {
            BLOG: OBSIDIAN_PAGE,
            OBSIDIAN_CACHE: '{"blog/A note.md": {}}',
            OBSIDIAN_NOTE: "Date Published: July 29, 2021\n\nWhat the note says.",
        }
        write_feeds([FEED], tmp_path, None, 20)
        assert web.requested == [BLOG, OBSIDIAN_CACHE, OBSIDIAN_NOTE]
        xml = (tmp_path / "site.xml").read_text()
        assert "<title>A note</title>" in xml
        assert "<published>2021-07-29T00:00:00Z</published>" in xml


TOO_DEEP = "[" * 200_000 + "]" * 200_000


class TestHostileJson:
    """One site's JSON must never stop the other feeds."""

    @pytest.mark.parametrize("depth", [2_000, 200_000])
    def test_nested_index_json(self, web: FakeWeb, depth: int) -> None:
        """Deep nesting is survived both when it can be decoded and when not."""
        nested = "[" * depth + "]" * depth
        page = f'<script id="__NEXT_DATA__">{nested}</script>'
        web.pages = {BLOG: page, PUBLIC_JSON: nested, EDS_SHEET: nested}
        assert scrape_index(BLOG) == ([], "")

    @pytest.mark.parametrize("content", ['["text"]', '{"@type": null}', TOO_DEEP])
    def test_bad_article_page_does_not_stop_the_run(
        self, web: FakeWeb, tmp_path: Path, content: str
    ) -> None:
        """The article is kept, and the next feed is still written."""
        script = f'<script type="application/ld+json">{content}</script>'
        web.pages = {
            BLOG: ANCHORS_PAGE,
            f"{BLOG}/from-anchors": script,
            "https://next.example/blog": ANCHORS_PAGE,
        }
        next_feed = {
            "name": "Next",
            "url": "https://next.example/blog",
            "output": "next.xml",
        }
        assert write_feeds([FEED, next_feed], tmp_path, None, 20) == []
        for name in ("site.xml", "next.xml"):
            assert "Found through anchors" in (tmp_path / name).read_text()


def jsonld(data: Any) -> str:
    """Return a JSON-LD script tag."""
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


OG_TAGS = (
    '<meta property="og:title" content="OG title">'
    '<meta property="og:description" content="OG description">'
    '<meta property="og:image" content="https://site.example/og.png">'
    '<meta property="article:published_time" content="2026-02-02">'
)
FULL_JSONLD = {
    "@type": "BlogPosting",
    "headline": "LD title",
    "description": "LD description",
    "image": "https://site.example/ld.png",
    "datePublished": "2026-01-01",
}
LONG_TEXT = "Real article text goes on for a while. " * 20


class TestArticleMetadata:
    """Tests for get_article_metadata() and the extractors behind it."""

    def test_jsonld_beats_open_graph(self, web: FakeWeb) -> None:
        """JSON-LD is the most reliable source, so it wins."""
        web.pages = {ARTICLE: OG_TAGS + jsonld(FULL_JSONLD)}
        assert get_article_metadata(ARTICLE) == {
            "title": "LD title",
            "description": "LD description",
            "image": "https://site.example/ld.png",
            "date": "2026-01-01",
        }

    def test_open_graph_fills_the_gaps(self, web: FakeWeb) -> None:
        """Each field falls back on its own."""
        web.pages = {
            ARTICLE: OG_TAGS + jsonld({"@type": "Article", "headline": "LD title"})
        }
        assert get_article_metadata(ARTICLE) == {
            "title": "LD title",
            "description": "OG description",
            "image": "https://site.example/og.png",
            "date": "2026-02-02",
        }

    @pytest.mark.parametrize(
        "scripts",
        [
            jsonld([{"@type": "Organization"}, FULL_JSONLD]),
            jsonld({**FULL_JSONLD, "@type": ["Thing", "NewsArticle"]}),
            jsonld({"@type": "WebSite", "headline": "Wrong"}) + jsonld(FULL_JSONLD),
            '<script type="application/ld+json">{oops</script>' + jsonld(FULL_JSONLD),
        ],
        ids=["in a list", "several types", "after another block", "after bad JSON"],
    )
    def test_finds_the_article_in_jsonld(self, web: FakeWeb, scripts: str) -> None:
        """The article is found among other JSON-LD, valid or not."""
        web.pages = {ARTICLE: scripts}
        assert get_article_metadata(ARTICLE)["title"] == "LD title"

    @pytest.mark.parametrize(
        ("image", "expected"),
        [
            (["https://site.example/1.png", "https://site.example/2.png"], "1.png"),
            ({"@type": "ImageObject", "url": "https://site.example/3.png"}, "3.png"),
            ([{"url": "https://site.example/4.png"}], "4.png"),
        ],
    )
    def test_jsonld_image_shapes(self, web: FakeWeb, image: Any, expected: str) -> None:
        """An image can be a URL, an object, or a list of either."""
        web.pages = {ARTICLE: jsonld({**FULL_JSONLD, "image": image})}
        assert (
            get_article_metadata(ARTICLE)["image"] == f"https://site.example/{expected}"
        )

    @pytest.mark.parametrize(
        "data",
        [
            None,
            "text",
            ["text", None, 1],
            {"@type": None},
            {"@type": [1, None]},
            {
                "@type": "Article",
                "headline": ["a"],
                "description": {"@value": "a"},
                "image": {"url": None},
                "datePublished": 2026,
            },
            {"@type": "Article", "headline": None, "image": [[]]},
        ],
    )
    def test_unusual_jsonld_is_ignored(self, web: FakeWeb, data: Any) -> None:
        """Values of the wrong type count as missing."""
        web.pages = {ARTICLE: jsonld(data) + OG_TAGS}
        assert get_article_metadata(ARTICLE) == {
            "title": "OG title",
            "description": "OG description",
            "image": "https://site.example/og.png",
            "date": "2026-02-02",
        }

    def test_page_without_metadata(self, web: FakeWeb) -> None:
        """Title tag, date near the heading and first real paragraph are used."""
        web.pages = {
            ARTICLE: (
                "<title> Plain title </title>"
                f"<p>We use cookies. {LONG_TEXT}</p><p>Too short</p>"
                "<div><h1>Heading</h1><span>March 3, 2026</span></div>"
                f"<p>{LONG_TEXT}</p>"
            )
        }
        meta = get_article_metadata(ARTICLE)
        assert meta["title"] == "Plain title"
        assert meta["date"] == "March 3, 2026"
        assert meta["description"] == LONG_TEXT[:PARAGRAPH_EXCERPT_LENGTH].strip()
        assert meta["image"] == ""

    def test_empty_page_and_missing_page_differ(self, web: FakeWeb) -> None:
        """Only a failed fetch gives {}, which is what stops it being cached."""
        web.pages = {ARTICLE: ""}
        assert get_article_metadata(ARTICLE) == {
            "title": "",
            "description": "",
            "image": "",
            "date": "",
        }
        assert get_article_metadata(f"{ARTICLE}-gone") == {}


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Return a config path that main() is told to use.

    main() changes the User-Agent and the log level globally; both are put
    back after the test.
    """
    path = tmp_path / "config.yaml"
    path.write_text(
        f"settings: {{output_dir: {tmp_path / 'out'}, max_items: 1}}\n"
        "feeds:\n"
        f"  - {{name: First Site, url: '{BLOG}'}}\n"
        "  - {name: Other, url: 'https://other.example/blog', output: o.xml}\n"
    )
    monkeypatch.setattr("crap2feed.FLARESOLVERR", FlareSolverrState())
    monkeypatch.setitem(SESSION.headers, "User-Agent", HONEST_USER_AGENT)
    level = logging.getLogger().level
    yield path
    logging.getLogger().setLevel(level)


def run_main(monkeypatch: pytest.MonkeyPatch, config: Path, *args: str) -> None:
    """Run the CLI with the given config and arguments."""
    monkeypatch.setattr("sys.argv", ["crap2feed", "--config", str(config), *args])
    main()


class TestConfig:
    """Tests for load_config() and the CLI options that depend on it."""

    def test_missing_config_creates_a_usable_example(self, tmp_path: Path) -> None:
        """The first run stops, but leaves a valid config to edit."""
        path = tmp_path / "new.yaml"
        with pytest.raises(SystemExit) as exc_info:
            load_config(path)
        assert exc_info.value.code == 1
        example = load_config(path)
        assert example["settings"]
        assert all(f["name"] and f["url"] for f in example["feeds"])

    def test_init_writes_the_example(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--init writes the example config and succeeds."""
        path = tmp_path / "new.yaml"
        run_main(monkeypatch, path, "--init")
        assert path.read_text() == EXAMPLE_CONFIG

    def test_settings_are_used(
        self, web: FakeWeb, config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """output_dir, max_items, --feed and the derived filename all apply."""
        web.pages = {BLOG: RELAXED_PAGE}
        run_main(monkeypatch, config, "--feed", "first")
        out = config.parent / "out"
        assert [p.name for p in out.glob("*.xml")] == ["first-site.xml"]
        assert (out / "first-site.xml").read_text().count("<entry>") == 1

    def test_list_shows_feeds_without_fetching(
        self,
        web: FakeWeb,
        config: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """--list prints every feed and its output file."""
        run_main(monkeypatch, config, "--list")
        printed = capsys.readouterr().out
        for text in ("First Site", BLOG, "first-site.xml", "Other", "o.xml"):
            assert text in printed
        assert web.requested == []

    def test_quiet_and_agent_flags(
        self, config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--quiet raises the root log level; --agent firefox changes the UA."""
        run_main(monkeypatch, config, "--list", "--quiet", "--agent", "firefox")
        assert logging.getLogger().level == logging.WARNING
        assert "Firefox" in str(SESSION.headers["User-Agent"])

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            ("", "No feeds defined"),
            ("# only a comment\n", "No feeds defined"),
            ("settings:\nfeeds:\n", "No feeds defined"),
            ("- a list\n", "must contain"),
        ],
    )
    def test_empty_or_wrong_config_is_explained(
        self,
        config: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        content: str,
        message: str,
    ) -> None:
        """The user gets a message, not a traceback."""
        config.write_text(content)
        with pytest.raises(SystemExit) as exc_info:
            run_main(monkeypatch, config)
        assert exc_info.value.code == 1
        assert message in caplog.text

    def test_empty_settings_use_the_defaults(
        self,
        config: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Feeds work without any settings."""
        config.write_text(f"settings:\nfeeds:\n  - {{name: A, url: '{BLOG}'}}\n")
        run_main(monkeypatch, config, "--list")
        assert "-> a.xml" in capsys.readouterr().out

    def test_nothing_to_do_is_an_error(
        self, config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No matching feed, or no feeds at all, exits with status 1."""
        with pytest.raises(SystemExit) as no_match:
            run_main(monkeypatch, config, "--feed", "nonexistent")
        config.write_text("feeds: []\n")
        with pytest.raises(SystemExit) as no_feeds:
            run_main(monkeypatch, config)
        assert no_match.value.code == no_feeds.value.code == 1


class TestCache:
    """Tests for the on-disk cache."""

    def test_flaresolverr_hosts_survive_a_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hosts saved by one process are known to the next."""
        path = tmp_path / CACHE_FILENAME
        before = FlareSolverrState(hosts={"site.example"})
        monkeypatch.setattr("crap2feed.FLARESOLVERR", before)
        cache = load_cache(path)
        save_flaresolverr_hosts(cache)
        save_cache(path, cache)

        after = FlareSolverrState()
        monkeypatch.setattr("crap2feed.FLARESOLVERR", after)
        seed_flaresolverr_hosts(load_cache(path))
        assert after.hosts == {"site.example"}

    def test_corrupt_cache_is_ignored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A half-written file costs a re-fetch, not a crash."""
        path = tmp_path / CACHE_FILENAME
        path.write_text('{"Site": {')
        assert load_cache(path) == {}
        assert "starting fresh" in caplog.text

    def test_unwritable_cache_is_only_a_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The feeds are already written by then, so carry on."""
        save_cache(tmp_path, {})  # A directory can't be written to as a file.
        assert "Could not write cache file" in caplog.text
