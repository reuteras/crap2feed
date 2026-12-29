#!/usr/bin/env python3
"""crap2feed — generic Atom feed generator for blogs that lack feeds.

Config file: crap2feed.yaml (or pass --config path/to/file)

Example config:
  feeds:
    - name: Pillar Security
      url: https://www.pillar.security/blog
      output: pillar.xml

    - name: Sekoia Blog
      url: https://www.sekoia.com/blog
      output: sekoia.xml

Usage:
  python3 crap2feed.py                        # generate all feeds from config
  python3 crap2feed.py --feed "Pillar Security"  # one feed only
  python3 crap2feed.py --config /etc/crap2feed.yaml
  python3 crap2feed.py --list                 # list configured feeds
  python3 crap2feed.py --quiet                # cron-friendly: warnings/errors only
  python3 crap2feed.py --copy /var/www/feeds  # also copy output files there
  python3 crap2feed.py --check https://example.com/blog  # test a URL, no config needed
  python3 crap2feed.py --serve                # serve feeds on demand over HTTP

The generated files can be served by any static file server, or crap2feed
can serve them itself on demand with --serve.
"""

import argparse
import json
import logging
import mimetypes
import re
import shutil
import sys
import threading
import time
import warnings
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote, unquote_plus, urljoin, urlparse

try:
    import requests
    import yaml
    from bs4 import BeautifulSoup, Tag, XMLParsedAsHTMLWarning
    from bs4.builder import ParserRejectedMarkup
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    sys.exit("Missing dependencies. Run: uv sync")

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
    level=logging.INFO,
    stream=sys.stderr,
)
log = logging.getLogger("crap2feed")

# ── HTTP config ────────────────────────────────────────────────────────────────


def _package_version() -> str:
    """Return the installed crap2feed version, or a dev fallback."""
    try:
        return installed_version("crap2feed")
    except PackageNotFoundError:
        return "0.0.0-dev"


# Honest by default: identifies the tool and where to complain about it, so
# site operators can allowlist/rate-limit it instead of lumping it in with
# generic browser traffic. --agent firefox opts into spoofing a browser UA.
HONEST_USER_AGENT = (
    f"crap2feed/{_package_version()} (+https://github.com/reuteras/crap2feed)"
)
FIREFOX_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0"
)

BASE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.7",
}
REQUEST_TIMEOUT = 20
DELAY = 0.6  # polite crawl delay between article fetches
MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # abort fetching an implausibly large page

# Back off and retry on rate-limiting/transient errors instead of hammering
# a site that's already telling us to slow down (respects Retry-After).
RETRY_TOTAL = 3
RETRY_BACKOFF_FACTOR = 1.0
RETRY_STATUS_FORCELIST = (429, 500, 502, 503, 504)

# ── FlareSolverr fallback ──────────────────────────────────────────────────────
#
# Some sites 403 plain HTTP clients (Cloudflare/bot-protection challenges).
# When settings.flaresolverr_url is configured, a 403 triggers a retry of
# that same URL through FlareSolverr's headless-browser API instead of
# giving up. .hosts remembers which hosts needed it this run, so later
# requests to the same host skip straight to FlareSolverr instead of
# spending a request on a 403 we already expect.


@dataclass
class FlareSolverrState:
    """Mutable FlareSolverr config, set once from settings in main()/check_url().

    A plain module-level `FLARESOLVERR_URL: str | None` would need a
    `global` statement (and ruff's PLW0603) to update from main() — bundling
    it in an object lets main() mutate an attribute instead of rebinding a
    module-level name.
    """

    url: str | None = None
    hosts: set[str] = field(default_factory=set)


FLARESOLVERR = FlareSolverrState()
FLARESOLVERR_TIMEOUT_MS = 60_000
FLARESOLVERR_REQUEST_TIMEOUT = 65  # a little above maxTimeout, for our own HTTP call
HTTP_FORBIDDEN = 403


# ── Date parsing ───────────────────────────────────────────────────────────────

# Naive formats only (assumed UTC); the one offset-aware format,
# "%Y-%m-%dT%H:%M:%S%z", is tried first, inline, in parse_date().
DATE_FORMATS = [
    "%Y-%m-%dT%H:%M:%SZ",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%B %d, %Y",  # July 20, 2026
    "%b %d, %Y",  # Jul 20, 2026
    "%d %B %Y",  # 20 July 2026
    "%d %b %Y",  # 20 Jul 2026
    "%B %Y",  # July 2026
]


def parse_date(s: str) -> datetime | None:
    """Parse an ISO 8601 date with offset, or any of the naive DATE_FORMATS."""
    if not s:
        return None
    s = s.strip().rstrip("Z")
    # Handle timezone offsets like +00:00
    s = re.sub(r"([+-]\d{2}):(\d{2})$", r"\1\2", s)
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        pass
    else:
        # Newer Pythons let %z match an empty offset, yielding a naive result.
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def to_rfc3339(dt: datetime | None) -> str:
    """Format a datetime as an RFC 3339 string (Atom's date format), defaulting to now."""
    if dt is None:
        dt = datetime.now(UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# Matches dates in various formats found near article links or headings
DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:[Z+-]\S*)?"
    r"|\d{4}-\d{2}-\d{2}"
    r"|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?"
    r"|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{1,2},?\s+\d{4}"
    r"|\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May"
    r"|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\s+\d{4})\b"
)


def find_date_near(tag: Tag, radius: int = 5) -> str:
    """Walk up/sideways in the DOM looking for a date string."""
    node: Tag | None = tag
    for _ in range(radius):
        if node is None:
            break
        text = node.get_text(" ", strip=True)
        m = DATE_RE.search(text)
        if m:
            return m.group(0)
        node = node.parent
    return ""


# ── Fetching ───────────────────────────────────────────────────────────────────


def build_session() -> requests.Session:
    """Build the shared HTTP session: honest UA, retry/backoff on the adapter."""
    session = requests.Session()
    session.headers.update(BASE_HEADERS)
    session.headers["User-Agent"] = HONEST_USER_AGENT
    retry = Retry(
        total=RETRY_TOTAL,
        backoff_factor=RETRY_BACKOFF_FACTOR,
        status_forcelist=RETRY_STATUS_FORCELIST,
        respect_retry_after_header=True,
        allowed_methods=frozenset({"GET"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


SESSION = build_session()


MAX_REDIRECTS = 5

# Everything a fetch of untrusted remote content is expected to raise:
# network/HTTP errors, our own ValueErrors (cross-host redirect, size cap,
# FlareSolverr failure), TypeErrors from FlareSolverr JSON of the wrong
# shape, JSON/Unicode decode errors (both ValueError subclasses), and
# html.parser rejecting hostile markup. Catch this rather than a bare
# Exception so genuine bugs still surface.
FETCH_ERRORS = (
    requests.RequestException,
    ValueError,
    TypeError,
    ParserRejectedMarkup,
)


def _fetch_direct_bytes(url: str) -> bytes:
    """Fetch a URL directly and return its size-limited response body.

    The URL is remote, untrusted content: redirects are resolved by hand
    (allow_redirects=False) so each hop's host can be checked *before* it is
    requested, rather than after — a check made post-hoc, after
    `requests` has already followed the redirect itself, would be too late:
    the request to the off-host target would already have gone out. The
    body is also capped, so a hostile or compromised server can't exhaust
    memory with an oversized response.
    """
    current = url
    original_netloc = urlparse(url).netloc
    for _ in range(MAX_REDIRECTS):
        r = SESSION.get(
            current, timeout=REQUEST_TIMEOUT, allow_redirects=False, stream=True
        )
        if r.is_redirect:
            location = r.headers.get("Location", "")
            r.close()
            next_url = urljoin(current, location)
            if urlparse(next_url).netloc != original_netloc:
                raise ValueError(
                    f"refused cross-host redirect from {current} to {next_url}"
                )
            current = next_url
            continue

        r.raise_for_status()
        content = bytearray()
        for chunk in r.iter_content(chunk_size=65536):
            content += chunk
            if len(content) > MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"response for {url} exceeded {MAX_RESPONSE_BYTES} bytes"
                )
        return bytes(content)

    raise ValueError(f"too many redirects fetching {url}")


# bs4's own XMLParsedAsHTMLWarning only names the line in this file that
# called BeautifulSoup(), which says nothing about *which* feed or URL served
# XML (e.g. in a cron mail). parse_html() logs that instead. A process-wide
# filter (rather than warnings.catch_warnings() per call) because the
# warnings state is global and catch_warnings() isn't thread-safe under
# --serve.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

# Name of the feed being generated, for log context in code (like fetch())
# that doesn't otherwise know which feed it's working for. A ContextVar, not
# a plain global, so concurrent --serve request threads don't clobber it.
CURRENT_FEED: ContextVar[str | None] = ContextVar("CURRENT_FEED", default=None)

XML_DECL_RE = re.compile(rb"^\s*<\?xml\b", re.IGNORECASE)
XML_FEED_ROOTS = frozenset({"rss", "feed", "rdf:rdf"})


def parse_html(markup: bytes | str, url: str) -> BeautifulSoup:
    """Parse fetched markup as HTML, logging context if it's really XML.

    A URL that returns XML where crap2feed expected an HTML page (an index or
    article page) usually means the site changed: the "blog" URL now serves
    a feed or sitemap, or a scraped link pointed at one. The warning names
    the feed, URL, and XML root element so that's diagnosable from a log.
    """
    raw = (
        markup.encode("utf-8", errors="replace") if isinstance(markup, str) else markup
    )
    soup = BeautifulSoup(raw, "html.parser")
    if XML_DECL_RE.match(raw.lstrip(b"\xef\xbb\xbf")) and soup.find("html") is None:
        root = next((t for t in soup.children if isinstance(t, Tag)), None)
        root_name = root.name if root is not None else "?"
        hint = (
            " (looks like an RSS/Atom feed; the site may publish a feed again)"
            if root_name.lower() in XML_FEED_ROOTS
            else ""
        )
        feed = CURRENT_FEED.get()
        log.warning(
            "%s%s returned an XML document <%s>, not HTML; parsing it as HTML anyway%s",
            f"[{feed}] " if feed else "",
            url,
            root_name,
            hint,
        )
    return soup


def _fetch_direct(url: str) -> BeautifulSoup:
    """Fetch a URL directly and parse it into a BeautifulSoup document."""
    return parse_html(_fetch_direct_bytes(url), url)


def parse_json(text: str | bytes | bytearray) -> Any:
    """Decode remote JSON, raising only ValueError if that isn't possible.

    json.loads() raises RecursionError for extremely nested input, which no
    caller expects and which would let one hostile page end the whole run.
    """
    try:
        return json.loads(text)
    except RecursionError as e:
        raise ValueError("JSON is nested too deeply") from e


def fetch_json(url: str) -> Any:
    """Fetch and decode a same-host, size-limited JSON resource directly."""
    return parse_json(_fetch_direct_bytes(url))


def fetch_via_flaresolverr(url: str) -> BeautifulSoup:
    """Fetch a URL through FlareSolverr's headless-browser API.

    Unlike _fetch_direct(), FlareSolverr follows any redirects itself inside
    its own browser session — crap2feed never sees the intermediate hops, so
    the same-host redirect guard in _fetch_direct() doesn't apply here.
    Enabling FlareSolverr means trusting its own network egress for the
    hosts routed through it. The response body still embeds whatever the
    hostile/compromised remote site sent back, so it's streamed and capped
    at MAX_RESPONSE_BYTES the same way _fetch_direct_bytes() caps a direct
    fetch — calling r.json() here instead would make `requests` buffer the
    entire body into memory before any size check could run, the same
    too-late-to-matter mistake the redirect handling above avoids.
    """
    payload: dict[str, Any] = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": FLARESOLVERR_TIMEOUT_MS,
    }
    r = requests.post(
        cast(str, FLARESOLVERR.url),
        json=payload,
        timeout=FLARESOLVERR_REQUEST_TIMEOUT,
        stream=True,
    )
    r.raise_for_status()
    content = bytearray()
    for chunk in r.iter_content(chunk_size=65536):
        content += chunk
        if len(content) > MAX_RESPONSE_BYTES:
            raise ValueError(
                f"FlareSolverr response for {url} exceeded {MAX_RESPONSE_BYTES} bytes"
            )
    data = parse_json(content)
    if not isinstance(data, dict):
        raise TypeError(f"FlareSolverr returned a non-object response for {url}")
    if data.get("status") != "ok":
        raise ValueError(f"FlareSolverr could not fetch {url}: {data.get('message')}")
    solution = data.get("solution")
    html = solution.get("response", "") if isinstance(solution, dict) else ""
    if not isinstance(html, str):
        raise TypeError(f"FlareSolverr returned a non-string page for {url}")
    return parse_html(html, url)


def fetch(url: str) -> BeautifulSoup:
    """Fetch a URL, transparently retrying through FlareSolverr on a 403.

    Direct fetches are tried first. If FlareSolverr is configured
    (FLARESOLVERR.url set) and the host has already been seen to need it
    this run, we skip straight to FlareSolverr; otherwise a 403 from a
    direct fetch triggers one retry through FlareSolverr and remembers the
    host for subsequent requests.
    """
    netloc = urlparse(url).netloc
    if FLARESOLVERR.url and netloc in FLARESOLVERR.hosts:
        return fetch_via_flaresolverr(url)

    try:
        return _fetch_direct(url)
    except requests.HTTPError as e:
        if (
            FLARESOLVERR.url
            and e.response is not None
            and e.response.status_code == HTTP_FORBIDDEN
        ):
            log.info("403 from %s; retrying via FlareSolverr", netloc)
            FLARESOLVERR.hosts.add(netloc)
            return fetch_via_flaresolverr(url)
        raise


# ── Article metadata extraction ────────────────────────────────────────────────


def extract_jsonld(soup: BeautifulSoup) -> dict[str, Any]:
    """Return first JSON-LD block that looks like an article.

    This is untrusted remote JSON, so nothing about its shape is assumed.
    Only the block itself is checked: its values can still be of any type.
    """
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = parse_json(tag.string or "")
        except ValueError:
            continue
        # Could be a list or a single object
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            t = obj.get("@type")
            types = " ".join(
                x for x in (t if isinstance(t, list) else [t]) if isinstance(x, str)
            )
            if any(x in types for x in ("Article", "BlogPosting", "NewsArticle")):
                return cast(dict[str, Any], obj)
    return {}


def text_or_empty(value: Any) -> str:
    """Return a JSON value stripped if it's a string, else an empty string."""
    return value.strip() if isinstance(value, str) else ""


def extract_og(soup: BeautifulSoup) -> dict[str, str]:
    """Extract Open Graph meta tags."""
    og: dict[str, str] = {}
    for tag in soup.find_all("meta"):
        prop = tag.get("property", "") or tag.get("name", "")
        content = str(tag.get("content", "") or "").strip()
        if not content:
            continue
        if prop in ("og:title", "twitter:title"):
            og.setdefault("title", content)
        elif prop in ("og:description", "description", "twitter:description"):
            og.setdefault("description", content)
        elif prop == "og:image":
            og.setdefault("image", content)
        elif prop in ("article:published_time", "og:article:published_time"):
            og.setdefault("date", content)
    return og


MIN_PARAGRAPH_LENGTH = 80
PARAGRAPH_EXCERPT_LENGTH = 500


def first_real_paragraph(soup: BeautifulSoup) -> str:
    """Fallback: first substantial <p> that isn't nav/footer boilerplate."""
    BOILERPLATE = re.compile(
        r"cookie|privacy|subscribe|copyright|newsletter|©|all rights reserved",
        re.IGNORECASE,
    )
    for p in soup.find_all("p"):
        text = p.get_text(" ", strip=True)
        if len(text) > MIN_PARAGRAPH_LENGTH and not BOILERPLATE.search(text):
            return str(text[:PARAGRAPH_EXCERPT_LENGTH])
    return ""


def get_article_metadata(url: str) -> dict[str, str]:
    """Fetch an article URL and return {title, description, image, date}."""
    try:
        soup = fetch(url)
    except FETCH_ERRORS as e:
        log.warning("  Could not fetch %s: %s", url, e)
        return {}

    jsonld = extract_jsonld(soup)
    og = extract_og(soup)

    title_fallback = (
        soup.title.string.strip() if soup.title and soup.title.string else ""
    )
    title = text_or_empty(jsonld.get("headline")) or og.get("title") or title_fallback
    description = (
        text_or_empty(jsonld.get("description"))
        or og.get("description")
        or first_real_paragraph(soup)
    )
    raw_image = jsonld.get("image")
    if isinstance(raw_image, list):
        raw_image = raw_image[0] if raw_image else ""
    if isinstance(raw_image, dict):
        raw_image = raw_image.get("url", "")
    image = text_or_empty(raw_image) or og.get("image", "")
    date_raw = text_or_empty(jsonld.get("datePublished")) or og.get("date", "")
    if not date_raw:
        # Some sites (e.g. Webflow-built blogs) render the published date as
        # plain text near the headline with no JSON-LD or OG date metadata
        # at all. Fall back to hunting for a date string near the <h1>.
        heading = soup.find("h1")
        if heading is not None:
            date_raw = find_date_near(heading)

    return {
        "title": title.strip(),
        "description": description.strip(),
        "image": image.strip(),
        "date": date_raw.strip(),
    }


# ── Index scraping ─────────────────────────────────────────────────────────────


MIN_SLUG_LENGTH = 5
MIN_LINK_TEXT_LENGTH = 10
LINK_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")


def anchor_title(a: Tag) -> str:
    """Return a title for an index-page link, or "" if it has no usable text.

    Many index pages wrap a whole "card" in one <a> (category, read time,
    title, excerpt, "Read More", tags), so the anchor's full text is not a
    title. If the anchor contains a heading element, use that heading's text;
    otherwise fall back to the anchor's own text.
    """
    heading = a.find(LINK_HEADING_TAGS)
    text = (heading or a).get_text(" ", strip=True)
    return text if len(text) > MIN_LINK_TEXT_LENGTH else ""


# ── __NEXT_DATA__ fallback ──────────────────────────────────────────────────
#
# Some blogs (e.g. security.apple.com/blog) render their post list entirely
# client-side from JSON embedded in a Next.js `__NEXT_DATA__` script tag,
# with no <a href> markup for individual posts anywhere in the raw HTML. The
# anchor-based scrape above finds nothing on those pages, so when it comes up
# empty we fall back to hunting through that embedded JSON for a list that
# looks like a set of blog posts.

NEXTDATA_TITLE_KEYS = ("title", "headline", "name")
NEXTDATA_LINK_KEYS = ("slug", "url", "link", "path")
NEXTDATA_DATE_KEYS = ("date", "publishedat", "published", "publishdate")
NEXTDATA_DESCRIPTION_KEYS = ("description", "excerpt", "summary")
NEXTDATA_DATE_BONUS = 100
NEXTDATA_DESCRIPTION_BONUS = 50

PUBLIC_BLOG_INDEX_PATH = "/bin/blog/blog-index.json"


def find_nextdata_json(soup: BeautifulSoup) -> Any:
    """Return the parsed payload of a Next.js __NEXT_DATA__ script tag, if any."""
    tag = soup.find("script", id="__NEXT_DATA__")
    if not isinstance(tag, Tag) or not tag.string:
        return None
    try:
        return parse_json(tag.string)
    except ValueError:
        return None


def find_nextdata_post_lists(node: Any) -> list[list[dict[str, Any]]]:
    """Collect lists of dicts, at any depth, that look like blog post entries.

    Walks the data with a stack and not by recursion, so untrusted JSON can't
    hit the recursion limit. Candidates are returned in document order.
    """
    candidates: list[list[dict[str, Any]]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            stack.extend(reversed(current.values()))
        elif isinstance(current, list):
            if current and all(isinstance(item, dict) for item in current):
                sample_keys = {str(k).lower() for k in current[0]}
                has_title = any(k in sample_keys for k in NEXTDATA_TITLE_KEYS)
                has_link = any(k in sample_keys for k in NEXTDATA_LINK_KEYS)
                if has_title and has_link:
                    candidates.append(cast("list[dict[str, Any]]", current))
            stack.extend(reversed(current))
    return candidates


def score_nextdata_post_list(items: list[dict[str, Any]]) -> int:
    """Rank a candidate post list by how much it looks like a full post index."""
    sample_keys = {str(k).lower() for k in items[0]}
    score = len(items)
    if any(k in sample_keys for k in NEXTDATA_DATE_KEYS):
        score += NEXTDATA_DATE_BONUS
    if any(k in sample_keys for k in NEXTDATA_DESCRIPTION_KEYS):
        score += NEXTDATA_DESCRIPTION_BONUS
    return score


def nextdata_item_to_article(
    item: dict[str, Any], blog_url: str, blog_netloc: str
) -> dict[str, str] | None:
    """Convert one __NEXT_DATA__ post entry into a {url, title, date_str} article."""

    def first_str(keys: tuple[str, ...]) -> str:
        for key in keys:
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    title = first_str(NEXTDATA_TITLE_KEYS)
    link = first_str(NEXTDATA_LINK_KEYS)
    if not title or not link:
        return None

    full_url = (
        link
        if link.startswith("http")
        else urljoin(blog_url.rstrip("/") + "/", link.lstrip("/"))
    )
    # Same host/scheme restriction as the anchor-based scrape: this JSON is
    # remote, untrusted content and must not be able to steer us off-host.
    parsed = urlparse(full_url)
    if parsed.scheme not in ("http", "https") or parsed.netloc != blog_netloc:
        return None

    article = {
        "url": full_url,
        "title": title,
        "date_str": first_str(NEXTDATA_DATE_KEYS),
    }
    description = first_str(NEXTDATA_DESCRIPTION_KEYS)
    if description:
        article["description"] = description
    return article


def scrape_index_nextdata(blog_url: str, soup: BeautifulSoup) -> list[dict[str, str]]:
    """Fallback index scrape for blogs whose post list only exists as JSON in a __NEXT_DATA__ script tag."""
    data = find_nextdata_json(soup)
    if data is None:
        return []

    candidates = find_nextdata_post_lists(data)
    if not candidates:
        return []

    best = max(candidates, key=score_nextdata_post_list)
    blog_netloc = urlparse(blog_url).netloc

    articles: dict[str, dict[str, str]] = {}
    for item in best:
        article = nextdata_item_to_article(item, blog_url, blog_netloc)
        if article and article["url"] not in articles:
            articles[article["url"]] = article
    return list(articles.values())


def public_blog_index_items_to_articles(
    blog_url: str, data: Any
) -> list[dict[str, str]]:
    """Convert entries from a public ``/bin/blog/blog-index.json`` index."""
    if not isinstance(data, list):
        return []

    parsed_blog = urlparse(blog_url)
    base = f"{parsed_blog.scheme}://{parsed_blog.netloc}"
    page_category = parsed_blog.path.rstrip("/").rsplit("/", 1)[-1].lower()
    articles: list[dict[str, str]] = []
    category_matches: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        path = item.get("url")
        if not isinstance(title, str) or not title.strip():
            continue
        if not isinstance(path, str):
            continue
        article_url = (
            base + "/blog" + path
            if path.startswith("/en-us/")
            else urljoin(base + "/", path)
        )
        parsed_article = urlparse(article_url)
        if (
            parsed_article.scheme not in ("http", "https")
            or parsed_article.netloc != parsed_blog.netloc
        ):
            continue
        article = {
            "url": article_url,
            "title": title.strip(),
            "date_str": str(item.get("blogPublishedDate") or "").strip(),
        }
        description = item.get("description")
        if isinstance(description, str) and description.strip():
            article["description"] = description.strip()
        articles.append(article)
        categories = item.get("categories")
        if isinstance(categories, list):
            category_names = {
                str(category).rsplit("/", 1)[-1].lower() for category in categories
            }
            if (
                page_category in category_names
                or page_category.removesuffix("s") in category_names
            ):
                category_matches.append(article)
    return category_matches or articles


def scrape_index_public_blog_json(blog_url: str) -> list[dict[str, str]]:
    """Try the conventional same-host public JSON blog-index path."""
    parsed = urlparse(blog_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return []
    index_url = f"{parsed.scheme}://{parsed.netloc}{PUBLIC_BLOG_INDEX_PATH}"
    try:
        data = fetch_json(index_url)
    except FETCH_ERRORS as e:
        log.info("No public blog index at %s: %s", index_url, e)
        return []
    return public_blog_index_items_to_articles(blog_url, data)


# ── AEM Edge Delivery Services sheet index fallback ─────────────────────────
#
# Sites on Adobe Experience Manager Edge Delivery Services (e.g.
# infoblox.com/blog) serve a block-markup shell whose post list is filled in
# client-side from a same-host "sheet" JSON index: {"data": [{path, title,
# ...}], ":type": "sheet"}. The index is conventionally /query-index.json or
# a per-section /<section>-index.json. Dates are Unix epoch seconds, and are
# the only trustworthy dates available: the article pages' published-time
# meta tag is the last *republish* time, not the post date — so articles
# from this strategy carry TRUST_INDEX_DATE_KEY and generate_feed() keeps
# the index date instead of the page's.

EDS_GENERIC_INDEX_PATH = "/query-index.json"
EDS_DATE_KEYS = ("publisheddate", "publishdate", "date", "published")
TRUST_INDEX_DATE_KEY = "trust_index_date"


def eds_index_urls(blog_url: str) -> list[str]:
    """Return the conventional same-host EDS sheet index URLs for a blog URL."""
    parsed = urlparse(blog_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return []
    base = f"{parsed.scheme}://{parsed.netloc}"
    urls = []
    segments = [s for s in parsed.path.split("/") if s]
    if segments:
        urls.append(f"{base}/{segments[0]}-index.json")
    urls.append(base + EDS_GENERIC_INDEX_PATH)
    return urls


def eds_date_to_str(value: Any) -> str:
    """Convert an EDS sheet date cell (epoch seconds, or a date string) to a date string."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, int | float):
        if value <= 0:
            return ""
        try:
            return datetime.fromtimestamp(value, UTC).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return ""
    return str(value).strip() if isinstance(value, str) else ""


def eds_sheet_to_articles(blog_url: str, data: Any) -> list[dict[str, str]]:
    """Convert an EDS sheet index into articles under the blog URL's path."""
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return []
    parsed_blog = urlparse(blog_url)
    base = f"{parsed_blog.scheme}://{parsed_blog.netloc}"
    prefix = parsed_blog.path.rstrip("/") + "/"

    articles: dict[str, dict[str, str]] = {}
    for row in data["data"]:
        if not isinstance(row, dict):
            continue
        title = row.get("title")
        path = row.get("path")
        if not isinstance(title, str) or not title.strip():
            continue
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        article_url = urljoin(base + "/", path)
        # The sheet is untrusted remote JSON: stay on the blog's own host.
        parsed_article = urlparse(article_url)
        if (
            parsed_article.scheme not in ("http", "https")
            or parsed_article.netloc != parsed_blog.netloc
            or article_url in articles
        ):
            continue
        lowered = {str(k).lower(): v for k, v in row.items()}
        date_str = next(
            (d for k in EDS_DATE_KEYS if (d := eds_date_to_str(lowered.get(k)))), ""
        )
        article = {"url": article_url, "title": title.strip(), "date_str": date_str}
        if date_str:
            article[TRUST_INDEX_DATE_KEY] = "1"
        description = row.get("description")
        if isinstance(description, str) and description.strip():
            article["description"] = description.strip()
        articles[article_url] = article
    return list(articles.values())


def scrape_index_eds_sheet(blog_url: str) -> list[dict[str, str]]:
    """Try the conventional same-host AEM Edge Delivery Services sheet indexes."""
    for index_url in eds_index_urls(blog_url):
        try:
            data = fetch_json(index_url)
        except FETCH_ERRORS as e:
            log.info("No EDS sheet index at %s: %s", index_url, e)
            continue
        articles = eds_sheet_to_articles(blog_url, data)
        if articles:
            return articles
    return []


# ── Obsidian Publish fallback ───────────────────────────────────────────────
#
# Obsidian Publish sites (e.g. chomp.ie) serve a bare app shell: no post
# links, no embedded post list. The shell does carry a `window.siteInfo`
# blob naming the site's uid and the Obsidian content host, which serves a
# JSON listing of every published note (/cache/<uid>) and each note's raw
# markdown (/access/<uid>/<path>.md). That content host is a different host
# from the blog, so it's only accepted if it matches OBSIDIAN_HOST_RE — a
# hostile index page can then at most point us at Obsidian's own servers.

OBSIDIAN_SITEINFO_RE = re.compile(r"window\.siteInfo\s*=\s*(\{.*?\})\s*;", re.DOTALL)
OBSIDIAN_HOST_RE = re.compile(r"publish-\d{1,3}\.obsidian\.md")
OBSIDIAN_UID_RE = re.compile(r"[0-9a-f]{32}")
OBSIDIAN_SHARED_HOST = "publish.obsidian.md"
OBSIDIAN_DATE_KEYS = ("date", "published", "pubdate", "created")
MARKDOWN_DATE_SCAN_LINES = 20
MARKDOWN_DATE_LINE_RE = re.compile(r"publish|date", re.IGNORECASE)
MARKDOWN_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
MARKDOWN_SKIP_BLOCK_RE = re.compile(r"\s*(?:#|!\[|<|```|\||---|>)")
MARKDOWN_WIKILINK_RE = re.compile(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]")
MARKDOWN_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
# `_` only at word edges, so identifiers like io_uring keep their underscores.
MARKDOWN_EMPHASIS_RE = re.compile(r"[*`]+|(?<!\w)_+|_+(?!\w)")


def parse_obsidian_siteinfo(soup: BeautifulSoup) -> dict[str, str]:
    """Return {uid, host, customurl, slug} from an Obsidian Publish page, if valid.

    Returns {} unless the uid and content host have the expected shape; the
    host check is what keeps an untrusted page from steering later fetches
    anywhere other than Obsidian's own content servers.
    """
    for script in soup.find_all("script"):
        m = OBSIDIAN_SITEINFO_RE.search(script.get_text())
        if not m:
            continue
        try:
            info = parse_json(m.group(1))
        except ValueError:
            return {}
        if not isinstance(info, dict):
            return {}
        uid, host = info.get("uid"), info.get("host")
        if not (
            isinstance(uid, str)
            and isinstance(host, str)
            and OBSIDIAN_UID_RE.fullmatch(uid)
            and OBSIDIAN_HOST_RE.fullmatch(host)
        ):
            log.warning("Ignoring Obsidian siteInfo with unexpected uid/host")
            return {}
        return {
            "uid": uid,
            "host": host,
            "customurl": str(info.get("customurl") or ""),
            "slug": str(info.get("slug") or ""),
        }
    return {}


def obsidian_site_prefix(blog_url: str, siteinfo: dict[str, str]) -> str:
    """Return the URL path prefix (no slashes) under which the site's notes live.

    Custom domains may mount a site below a path (customurl
    "obsidian.md/help"); sites on the shared publish.obsidian.md host live
    under their first path segment.
    """
    parsed = urlparse(blog_url)
    custom = urlparse("//" + siteinfo.get("customurl", ""))
    if custom.netloc and custom.netloc == parsed.netloc:
        return custom.path.strip("/")
    if parsed.netloc == OBSIDIAN_SHARED_HOST:
        return siteinfo.get("slug") or parsed.path.strip("/").split("/", 1)[0]
    return ""


def obsidian_cache_to_articles(
    blog_url: str, siteinfo: dict[str, str], data: Any
) -> list[dict[str, str]]:
    """Convert an Obsidian Publish /cache/<uid> listing into article dicts.

    Keeps markdown notes inside the folder the index URL points at (every
    note when the index is the site root). Each article also carries a
    `markdown_url` for fetching the note's raw markdown.
    """
    if not isinstance(data, dict):
        return []
    parsed = urlparse(blog_url)
    prefix = obsidian_site_prefix(blog_url, siteinfo)
    root = f"{parsed.scheme}://{parsed.netloc}/" + (f"{prefix}/" if prefix else "")
    folder = unquote_plus(parsed.path).strip("/")
    if prefix and (folder == prefix or folder.startswith(prefix + "/")):
        folder = folder[len(prefix) :].strip("/")
    access_base = f"https://{siteinfo['host']}/access/{siteinfo['uid']}/"

    articles: list[dict[str, str]] = []
    for path, meta in data.items():
        if not isinstance(path, str) or not path.endswith(".md"):
            continue
        if folder and not path.startswith(folder + "/"):
            continue
        note = path.removesuffix(".md")
        article = {
            "url": root + quote(note.replace(" ", "+"), safe="/+"),
            "title": note.rsplit("/", 1)[-1].strip(),
            "date_str": "",
            "markdown_url": access_base + quote(path),
        }
        frontmatter = meta.get("frontmatter") if isinstance(meta, dict) else None
        if isinstance(frontmatter, dict):
            for key in OBSIDIAN_DATE_KEYS:
                if frontmatter.get(key):
                    article["date_str"] = str(frontmatter[key])
                    break
        if article["title"]:
            articles.append(article)
    return articles


def scrape_index_obsidian_publish(
    blog_url: str, soup: BeautifulSoup
) -> list[dict[str, str]]:
    """List notes of an Obsidian Publish site from its content-host cache JSON."""
    siteinfo = parse_obsidian_siteinfo(soup)
    if not siteinfo:
        return []
    cache_url = f"https://{siteinfo['host']}/cache/{siteinfo['uid']}"
    try:
        data = fetch_json(cache_url)
    except FETCH_ERRORS as e:
        log.info("No Obsidian Publish cache at %s: %s", cache_url, e)
        return []
    return obsidian_cache_to_articles(blog_url, siteinfo, data)


def _markdown_plain_text(block: str) -> str:
    """Strip common markdown/wikilink syntax from a paragraph, keeping its text."""
    text = MARKDOWN_WIKILINK_RE.sub(r"\1", block)
    text = MARKDOWN_LINK_RE.sub(r"\1", text)
    text = MARKDOWN_EMPHASIS_RE.sub("", text)
    return " ".join(text.split())


def parse_markdown_metadata(markdown: str) -> dict[str, str]:
    """Extract {title, description, date} from a note's raw markdown.

    The date comes from YAML frontmatter if present, else from a date on an
    early line mentioning "publish"/"date" (e.g. "Original Date Published:
    July 29, 2021"). The description is the first prose paragraph.
    """
    meta = {"title": "", "description": "", "date": ""}
    body = markdown
    fm = MARKDOWN_FRONTMATTER_RE.match(markdown)
    if fm:
        body = markdown[fm.end() :]
        try:
            front = yaml.safe_load(fm.group(1))
        except yaml.YAMLError:
            front = None
        if isinstance(front, dict):
            meta["title"] = str(front.get("title") or "")
            meta["description"] = str(front.get("description") or "")
            for key in OBSIDIAN_DATE_KEYS:
                if front.get(key):
                    meta["date"] = str(front[key])
                    break

    if not meta["date"]:
        for line in body.splitlines()[:MARKDOWN_DATE_SCAN_LINES]:
            m = DATE_RE.search(line)
            if m and MARKDOWN_DATE_LINE_RE.search(line):
                meta["date"] = m.group(0)
                break

    if not meta["description"]:
        fallback = ""
        for block in re.split(r"\n\s*\n", body):
            if not block.strip() or MARKDOWN_SKIP_BLOCK_RE.match(block):
                continue
            text = _markdown_plain_text(block)
            if len(text) > MIN_PARAGRAPH_LENGTH:
                meta["description"] = text[:PARAGRAPH_EXCERPT_LENGTH]
                break
            fallback = fallback or text
        meta["description"] = meta["description"] or fallback[:PARAGRAPH_EXCERPT_LENGTH]
    return meta


def get_markdown_metadata(url: str) -> dict[str, str]:
    """Fetch a raw markdown note (e.g. Obsidian Publish) and extract its metadata."""
    try:
        markdown = _fetch_direct_bytes(url).decode("utf-8", errors="replace")
    except FETCH_ERRORS as e:
        log.warning("  Could not fetch %s: %s", url, e)
        return {}
    return parse_markdown_metadata(markdown)


def fetch_article_metadata(article: dict[str, str]) -> dict[str, str]:
    """Fetch metadata for an index entry, from its raw markdown when it has one.

    Obsidian Publish article pages are the same bare app shell as the index
    (title "<note> - <site name>", no description), so notes found via
    scrape_index_obsidian_publish() are read from their markdown instead.
    """
    if article.get("markdown_url"):
        meta = get_markdown_metadata(article["markdown_url"])
        if meta and not meta.get("title"):
            meta["title"] = title_from_url(article["url"])
        return meta
    return get_article_metadata(article["url"])


def title_from_url(url: str) -> str:
    """Derive a title from a URL's last path segment ("A+Post%3F" -> "A Post?")."""
    return unquote_plus(urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]).strip()


def scrape_index_anchors(
    blog_url: str, soup: BeautifulSoup
) -> dict[str, dict[str, str]]:
    """Scrape article links directly out of the index page's <a> tags.

    Returns {url: {url, title, date_str}}.
    """
    parsed = urlparse(blog_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    blog_netloc = parsed.netloc
    blog_path = parsed.path.rstrip("/")

    articles: dict[str, dict[str, str]] = {}  # url -> info

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).split("?")[0].split("#")[0]

        # Resolve relative URLs
        if href.startswith("http"):
            full_url = href
        elif href.startswith("/"):
            full_url = base + href
        else:
            full_url = urljoin(blog_url, href)

        # The index page is untrusted, remote content: an <a> tag on it
        # could point anywhere (a different host, a private/internal
        # address, a non-http scheme). Only ever follow links that stay on
        # the configured blog's own host and scheme.
        full_parsed = urlparse(full_url)
        if full_parsed.scheme not in ("http", "https"):
            continue
        if full_parsed.netloc != blog_netloc:
            continue

        # Must be under the same blog path and not be the index itself
        link_path = full_parsed.path.rstrip("/")
        if not link_path.startswith(blog_path + "/"):
            continue
        # Skip paths that are clearly category/tag/author pages (short suffixes)
        suffix = link_path[len(blog_path) :]
        if suffix.count("/") > 1:
            continue  # too many levels deep
        # Skip very short slugs that are likely categories
        slug = suffix.strip("/")
        if len(slug) < MIN_SLUG_LENGTH:
            continue

        if full_url in articles:
            continue

        # Try to get the title from the link text itself
        title = anchor_title(a)

        date_str = find_date_near(a)

        articles[full_url] = {
            "url": full_url,
            "title": title,
            "date_str": date_str,
        }

    return articles


MIN_ARTICLE_CARDS = 2


def scrape_index_article_cards(
    blog_url: str, soup: BeautifulSoup
) -> list[dict[str, str]]:
    """Scrape post links from <article> "cards" whose heading links to the post.

    Some blogs (e.g. www.ntop.org/blog/) publish every post at the site
    root (/<slug>/), not under the index's own path, so scrape_index_anchors
    finds nothing -- and since each post has its own first path segment,
    scrape_index_anchors_relaxed's largest group ends up being /tag/ or
    /category/ links instead. The markup itself is unambiguous, though:
    each post is an <article> element whose heading (<h2><a href>) links to
    it. Only that heading link is taken from each card, so category/tag
    chips and "Read more" links inside the card are ignored. Dates come from
    a <time datetime> inside the card, falling back to a date in its text.
    """
    blog_netloc = urlparse(blog_url).netloc
    articles: dict[str, dict[str, str]] = {}

    for card in soup.find_all("article"):
        link = None
        for heading in card.find_all(LINK_HEADING_TAGS):
            link = heading.find("a", href=True)
            if link is not None:
                break
        if link is None:
            continue

        href = str(link["href"]).split("?")[0].split("#")[0]
        full_url = urljoin(blog_url, href)
        # Same same-host/scheme restriction as scrape_index_anchors -- this
        # is still untrusted, remote content.
        full_parsed = urlparse(full_url)
        if full_parsed.scheme not in ("http", "https"):
            continue
        if full_parsed.netloc != blog_netloc:
            continue
        if full_url in articles:
            continue

        time_tag = card.find("time")
        date_str = str(time_tag.get("datetime") or "") if time_tag else ""
        if not parse_date(date_str):
            # Search only this card's text: walking up past the card (as
            # find_date_near does) could pick up a neighbouring post's date.
            m = DATE_RE.search(card.get_text(" ", strip=True))
            date_str = m.group(0) if m else ""

        articles[full_url] = {
            "url": full_url,
            "title": link.get_text(" ", strip=True),
            "date_str": date_str,
        }

    if len(articles) < MIN_ARTICLE_CARDS:
        return []
    return list(articles.values())


MIN_RELAXED_GROUP_SIZE = 3


def scrape_index_anchors_relaxed(
    blog_url: str, soup: BeautifulSoup
) -> list[dict[str, str]]:
    """Fallback anchor scrape for blogs whose article links aren't nested under the index page's own path.

    scrape_index_anchors requires article links to live under the index
    page's own path (e.g. index at /blog, articles at /blog/<slug>). Some
    blogs instead publish the index at one path and every article under a
    *different* one (e.g. index at /blog, articles at /blogs/<slug>) -- a
    plain sibling-directory split, not any particular CMS's doing. Since
    that strategy already found nothing, this pass drops the path-nesting
    requirement, but to avoid mistaking scattered nav/footer links (on
    sites that render full navigation in raw HTML) for articles, it groups
    same-host candidate links by their first path segment and keeps only
    the single largest group -- and only if that group is big enough to
    look like a real post index rather than a couple of stray links.
    """
    parsed = urlparse(blog_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    blog_netloc = parsed.netloc
    index_path = parsed.path.rstrip("/")

    candidates: dict[str, dict[str, str]] = {}
    groups: dict[str, list[str]] = {}

    for a in soup.find_all("a", href=True):
        href = str(a["href"]).split("?")[0].split("#")[0]

        if href.startswith("http"):
            full_url = href
        elif href.startswith("/"):
            full_url = base + href
        else:
            full_url = urljoin(blog_url, href)

        # Same same-host/scheme restriction as scrape_index_anchors -- this
        # is still untrusted, remote content.
        full_parsed = urlparse(full_url)
        if full_parsed.scheme not in ("http", "https"):
            continue
        if full_parsed.netloc != blog_netloc:
            continue

        link_path = full_parsed.path.rstrip("/")
        if not link_path or link_path == index_path:
            continue

        segments = link_path.strip("/").split("/")
        if len(segments[-1]) < MIN_SLUG_LENGTH:
            continue

        if full_url in candidates:
            continue

        title = anchor_title(a)
        date_str = find_date_near(a)

        candidates[full_url] = {
            "url": full_url,
            "title": title,
            "date_str": date_str,
        }
        groups.setdefault(segments[0], []).append(full_url)

    if not groups:
        return []

    best_urls = max(groups.values(), key=len)
    if len(best_urls) < MIN_RELAXED_GROUP_SIZE:
        return []

    return [candidates[u] for u in best_urls]


INDEX_STRATEGY_ANCHORS = "anchors"
INDEX_STRATEGY_NEXTDATA = "nextdata"
INDEX_STRATEGY_ARTICLE_CARDS = "article_cards"
INDEX_STRATEGY_ANCHORS_RELAXED = "anchors_relaxed"
INDEX_STRATEGY_PUBLIC_JSON = "public_json"
INDEX_STRATEGY_OBSIDIAN = "obsidian_publish"
INDEX_STRATEGY_EDS_SHEET = "eds_sheet"

# Strategies that fetch their own URL instead of parsing the blog's HTML,
# in fallback order. A feed remembered to need one of these skips the HTML
# fetch entirely (see scrape_index).
JSON_INDEX_STRATEGIES: dict[str, Callable[[str], list[dict[str, str]]]] = {
    INDEX_STRATEGY_PUBLIC_JSON: scrape_index_public_blog_json,
    INDEX_STRATEGY_EDS_SHEET: scrape_index_eds_sheet,
}


def _try_html_index_strategy(
    name: str, blog_url: str, soup: BeautifulSoup
) -> list[dict[str, str]]:
    """Run one of the HTML-based index strategies against an already-fetched page."""
    if name == INDEX_STRATEGY_ANCHORS:
        return list(scrape_index_anchors(blog_url, soup).values())
    if name == INDEX_STRATEGY_NEXTDATA:
        return scrape_index_nextdata(blog_url, soup)
    if name == INDEX_STRATEGY_ARTICLE_CARDS:
        return scrape_index_article_cards(blog_url, soup)
    if name == INDEX_STRATEGY_ANCHORS_RELAXED:
        return scrape_index_anchors_relaxed(blog_url, soup)
    if name == INDEX_STRATEGY_OBSIDIAN:
        return scrape_index_obsidian_publish(blog_url, soup)
    return []


def scrape_index(
    blog_url: str, max_items: int = 25, known_strategy: str | None = None
) -> tuple[list[dict[str, str]], str]:
    """Scrape the blog index page.

    `known_strategy` is the strategy that worked last time (from the
    cache), if any -- trying it first avoids re-probing every strategy on
    every run. This matters most for the JSON_INDEX_STRATEGIES, which
    fetch a completely different URL from the blog's HTML page: a site
    known to only work that way skips fetching the (unused) HTML index
    entirely, instead of paying for both requests forever. If the known
    strategy comes up empty (e.g. the site changed layout), this falls
    back to probing all strategies as usual.

    Returns (articles sorted newest-first and capped to max_items, the
    name of the strategy that produced them -- "" if none did).
    """
    log.info("Fetching index: %s", blog_url)

    article_list: list[dict[str, str]] = []
    used_strategy = ""

    if known_strategy in JSON_INDEX_STRATEGIES:
        article_list = JSON_INDEX_STRATEGIES[known_strategy](blog_url)
        if article_list:
            used_strategy = known_strategy

    if not article_list:
        try:
            soup = fetch(blog_url)
        except FETCH_ERRORS as e:
            log.error("Failed to fetch index %s: %s", blog_url, e)
            return [], used_strategy

        html_strategies = [
            INDEX_STRATEGY_ANCHORS,
            INDEX_STRATEGY_NEXTDATA,
            INDEX_STRATEGY_ARTICLE_CARDS,
            INDEX_STRATEGY_ANCHORS_RELAXED,
            INDEX_STRATEGY_OBSIDIAN,
        ]
        if known_strategy in html_strategies:
            html_strategies.remove(known_strategy)
            html_strategies.insert(0, known_strategy)

        for strategy_name in html_strategies:
            article_list = _try_html_index_strategy(strategy_name, blog_url, soup)
            if article_list:
                used_strategy = strategy_name
                break

        for strategy_name, strategy in JSON_INDEX_STRATEGIES.items():
            if article_list:
                break
            if strategy_name == known_strategy:
                continue  # Already tried (and failed) above.
            article_list = strategy(blog_url)
            if article_list:
                used_strategy = strategy_name

    def sort_key(item: dict[str, str]) -> datetime:
        dt = parse_date(item["date_str"])
        return dt or datetime.min.replace(tzinfo=UTC)

    sorted_articles = sorted(article_list, key=sort_key, reverse=True)
    return sorted_articles[:max_items], used_strategy


# ── Feed building ──────────────────────────────────────────────────────────────


# Control characters that are not legal in XML 1.0 text content, per
# https://www.w3.org/TR/xml/#charsets. Remote content (titles/descriptions
# scraped from third-party pages) may contain these; strip them so a
# malformed source can't produce an invalid feed.
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def xml_escape(s: str) -> str:
    """Escape special characters for embedding in XML text/attribute content."""
    cleaned = _XML_ILLEGAL_CHARS_RE.sub("", str(s))
    return (
        cleaned.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def build_atom(feed_name: str, blog_url: str, articles: list[dict[str, str]]) -> str:
    """Render a list of articles as an Atom 1.0 XML document."""
    now = to_rfc3339(None)

    entries: list[str] = []
    for a in articles:
        title = xml_escape(a.get("title") or "Untitled")
        url = xml_escape(a["url"])
        desc = xml_escape(a.get("description") or title)
        img = a.get("image", "")
        dt = parse_date(a.get("date") or a.get("date_str") or "")
        updated = to_rfc3339(dt)

        img_html = (
            f'&lt;img src="{xml_escape(img)}" style="max-width:100%;margin-bottom:1em"/&gt;&lt;br/&gt;'
            if img
            else ""
        )
        enclosure = ""
        if img:
            mime = mimetypes.guess_type(img)[0] or "image/jpeg"
            enclosure = f'\n      <link rel="enclosure" href="{xml_escape(img)}" type="{mime}"/>'

        entries.append(f"""  <entry>
    <title>{title}</title>
    <link href="{url}"/>
    <id>{url}</id>
    <updated>{updated}</updated>
    <published>{updated}</published>{enclosure}
    <content type="html">{img_html}{desc}</content>
  </entry>""")

    entries_xml = "\n".join(entries)
    feed_name_esc = xml_escape(feed_name)
    blog_url_esc = xml_escape(blog_url)

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>{feed_name_esc}</title>
  <subtitle>Atom feed for {feed_name_esc} generated by crap2feed</subtitle>
  <link href="{blog_url_esc}" rel="alternate"/>
  <link href="{blog_url_esc}" rel="self"/>
  <id>{blog_url_esc}</id>
  <updated>{now}</updated>
  <author>
    <name>{feed_name_esc}</name>
  </author>
{entries_xml}
</feed>
"""


# ── Per-feed generation ────────────────────────────────────────────────────────


class FeedUnavailableError(Exception):
    """A feed's index could not be fetched, or no articles were found on it."""


def generate_feed(
    cfg: dict[str, str],
    cache: dict[str, dict[str, dict[str, str]]],
    max_items: int = 20,
) -> str:
    """Generate Atom XML for one feed config entry.

    `cache` maps feed name -> {article url -> metadata}, plus one reserved
    entry per feed (CACHE_META_KEY) recording which index strategy last
    worked for it. Articles already present in the cache are reused as-is
    instead of being re-fetched, so that unchanged items don't appear to
    update on every run and so that we don't hammer the source site for
    pages we've already seen. The remembered strategy serves the same
    purpose for the index page itself: see scrape_index().

    Raises FeedUnavailableError rather than returning an empty feed, so
    callers can keep the last good copy and report the failure.
    """
    token = CURRENT_FEED.set(cfg["name"])
    try:
        return _generate_feed(cfg, cache, max_items)
    finally:
        CURRENT_FEED.reset(token)


def _generate_feed(
    cfg: dict[str, str],
    cache: dict[str, dict[str, dict[str, str]]],
    max_items: int,
) -> str:
    """Do the work of generate_feed(), with CURRENT_FEED already set."""
    name = cfg["name"]
    url = cfg["url"]
    feed_cache = cache.setdefault(name, {})
    known_strategy = feed_cache.get(CACHE_META_KEY, {}).get("index_strategy")

    articles, used_strategy = scrape_index(
        url, max_items=max_items, known_strategy=known_strategy
    )
    if not articles:
        raise FeedUnavailableError(f"no articles found at {url}")
    if used_strategy:
        feed_cache[CACHE_META_KEY] = {"index_strategy": used_strategy}

    new_count = sum(1 for a in articles if a["url"] not in feed_cache)
    log.info(
        "[%s] Found %d articles using '%s' index strategy (%d cached, %d new)",
        name,
        len(articles),
        used_strategy,
        len(articles) - new_count,
        new_count,
    )

    for i, a in enumerate(articles):
        cached = feed_cache.get(a["url"])
        if cached:
            a.update(cached)
            continue

        log.info("  [%d/%d] %s", i + 1, len(articles), a["url"].split("/")[-1])
        meta = fetch_article_metadata(a)
        # Only overwrite if better data was found
        if meta.get("title") and len(meta["title"]) > len(a.get("title", "")):
            a["title"] = meta["title"]
        if meta.get("description"):
            a["description"] = meta["description"]
        if meta.get("image"):
            a["image"] = meta["image"]
        if meta.get("date") and not a.get(TRUST_INDEX_DATE_KEY):
            a["date"] = meta["date"]
        time.sleep(DELAY)

        if not meta:
            # The fetch failed (already logged). Use what the index gave us
            # for now, but don't cache it, so the next run tries again.
            continue

        feed_cache[a["url"]] = {
            "title": a.get("title", ""),
            "description": a.get("description", ""),
            "image": a.get("image", ""),
            "date": a.get("date", ""),
        }

    # Drop cache entries for articles that fell off the index page (but
    # keep the reserved strategy entry, which isn't an article URL).
    current_urls = {a["url"] for a in articles}
    for stale_url in list(feed_cache):
        if stale_url != CACHE_META_KEY and stale_url not in current_urls:
            del feed_cache[stale_url]

    return build_atom(name, url, articles)


# ── Config ─────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG = Path("crap2feed.yaml")

EXAMPLE_CONFIG = """\
# crap2feed configuration
# Run: python3 crap2feed.py

settings:
  max_items: 20          # articles per feed
  output_dir: ./feeds    # where to write .xml files

feeds:
  - name: Pillar Security Blog
    url: https://www.pillar.security/blog
    output: pillar.xml

  - name: Sekoia Blog
    url: https://www.sekoia.com/blog
    output: sekoia.xml

  - name: AAIF Blog
    url: https://aaif.io/blog
    output: aaif.xml
"""


def load_config(path: Path) -> dict[str, Any]:
    """Load the YAML config file, creating an example one if missing.

    The result always has `settings` and `feeds`, even if the file is empty
    or has nothing under one of those keys.
    """
    if not path.exists():
        log.error("Config file not found: %s", path)
        log.info("Creating example config at %s", path)
        path.write_text(EXAMPLE_CONFIG)
        log.info("Edit it and re-run.")
        sys.exit(1)
    with open(path) as f:
        config = yaml.safe_load(f)
    if config is None:
        config = {}
    if not isinstance(config, dict):
        log.error("Config file %s must contain 'settings:' and 'feeds:'", path)
        sys.exit(1)
    return {
        **config,
        "settings": config.get("settings") or {},
        "feeds": config.get("feeds") or [],
    }


# ── Metadata cache ─────────────────────────────────────────────────────────────

CACHE_FILENAME = ".crap2feed_cache.json"

# Reserved keys mixed into the cache alongside real feed names / article
# URLs. Both fit the existing dict[str, dict[str, str]] shape, so they
# don't need a schema change -- just care to skip them where the code
# iterates feed names or article URLs.
CACHE_META_KEY = "__meta__"  # per-feed: {"index_strategy": "..."}
CACHE_HOSTS_KEY = "__hosts__"  # top-level: {netloc: {"flaresolverr": "1"}}


def load_cache(path: Path) -> dict[str, dict[str, dict[str, str]]]:
    """Load the article metadata cache from disk, if present."""
    if not path.exists():
        return {}
    try:
        return cast(dict[str, dict[str, dict[str, str]]], json.loads(path.read_text()))
    except (json.JSONDecodeError, OSError) as e:
        log.warning("Could not read cache file %s (%s), starting fresh", path, e)
        return {}


def save_cache(path: Path, cache: dict[str, dict[str, dict[str, str]]]) -> None:
    """Persist the article metadata cache to disk."""
    try:
        path.write_text(json.dumps(cache, indent=2))
    except OSError as e:
        log.warning("Could not write cache file %s: %s", path, e)


def seed_flaresolverr_hosts(cache: dict[str, dict[str, dict[str, str]]]) -> None:
    """Restore hosts previously found to need FlareSolverr.

    Without this, each fresh process (e.g. a new cron run) has to rediscover
    that a host needs FlareSolverr by spending one wasted direct request that
    gets a 403 before it falls back -- forever. Seeding FLARESOLVERR.hosts
    from the persisted cache means that discovery only happens once.
    """
    hosts_meta = cache.get(CACHE_HOSTS_KEY, {})
    for host, info in hosts_meta.items():
        if info.get("flaresolverr") == "1":
            FLARESOLVERR.hosts.add(host)


def save_flaresolverr_hosts(cache: dict[str, dict[str, dict[str, str]]]) -> None:
    """Persist hosts known (this run or a previous one) to need FlareSolverr."""
    hosts_meta = cache.setdefault(CACHE_HOSTS_KEY, {})
    for host in FLARESOLVERR.hosts:
        hosts_meta[host] = {"flaresolverr": "1"}


# ── HTTP serving ───────────────────────────────────────────────────────────────


@dataclass
class ServeConfig:
    """Settings for --serve, bundled to keep FeedServer/serve()'s signatures short."""

    output_dir: Path
    cache_path: Path
    max_items: int
    ttl: int
    host: str
    port: int


class FeedServer(ThreadingHTTPServer):
    """HTTP server that generates feeds on demand, reusing a TTL'd copy on disk.

    feed_locks holds one lock per feed, pre-populated at construction time
    (rather than created lazily on first request) so concurrent requests for
    a never-before-seen feed can't race to create two different locks for
    it. cache_lock guards only the shared on-disk metadata cache file
    (save_cache); it deliberately does *not* wrap feed generation itself, so
    two different feeds can be regenerated concurrently instead of
    serializing on one global lock. failed_at remembers when a feed last
    failed, so a broken site is retried once per TTL and not on every poll;
    each entry is only touched while holding that feed's lock.
    """

    def __init__(
        self,
        feeds: list[dict[str, str]],
        config: ServeConfig,
        handler_class: type[BaseHTTPRequestHandler],
    ) -> None:
        """Set up per-feed state and start listening."""
        super().__init__((config.host, config.port), handler_class)
        self.feeds_by_output: dict[str, dict[str, str]] = {
            f["output"]: f for f in feeds
        }
        self.output_dir = config.output_dir
        self.cache_path = config.cache_path
        self.cache = load_cache(config.cache_path)
        seed_flaresolverr_hosts(self.cache)
        self.max_items = config.max_items
        self.ttl = config.ttl
        self.cache_lock = threading.Lock()
        self.feed_locks: dict[str, threading.Lock] = {
            output: threading.Lock() for output in self.feeds_by_output
        }
        self.failed_at: dict[str, float] = {}

    def get_feed_xml(self, feed_cfg: dict[str, str]) -> str:
        """Return this feed's XML, regenerating it only if older than the TTL.

        Raises FeedUnavailableError if regenerating fails, or did so less
        than one TTL ago. The copy on disk is left alone in that case.
        """
        out_name = feed_cfg["output"]
        out_path = self.output_dir / out_name
        with self.feed_locks[out_name]:
            if out_path.exists():
                age = time.time() - out_path.stat().st_mtime
                if age < self.ttl:
                    return out_path.read_text(encoding="utf-8")

            failed_at = self.failed_at.get(out_name)
            if failed_at is not None and time.monotonic() - failed_at < self.ttl:
                raise FeedUnavailableError("failed recently, not retrying yet")

            log.info("=== %s ===", feed_cfg["name"])
            try:
                xml = generate_feed(feed_cfg, self.cache, max_items=self.max_items)
            except FeedUnavailableError as e:
                log.error("[%s] Feed not updated: %s", feed_cfg["name"], e)
                self.failed_at[out_name] = time.monotonic()
                raise
            self.failed_at.pop(out_name, None)
            out_path.write_text(xml, encoding="utf-8")
            with self.cache_lock:
                save_flaresolverr_hosts(self.cache)
                save_cache(self.cache_path, self.cache)
            return xml


class FeedHandler(BaseHTTPRequestHandler):
    """Serves configured feeds by exact output filename; nothing else."""

    server: FeedServer

    def do_GET(self) -> None:
        """Serve a feed's XML, 404ing for anything not in the configured feed list."""
        name = self.path.lstrip("/")
        feed_cfg = self.server.feeds_by_output.get(name)
        if feed_cfg is None:
            self.send_error(404, "Unknown feed")
            return
        try:
            xml = self.server.get_feed_xml(feed_cfg)
        except FeedUnavailableError:
            self.send_error(502, "Could not get articles from the source site")
            return
        except Exception:
            log.exception("Failed to generate feed for %s", self.path)
            self.send_error(500, "Feed generation failed")
            return
        body = xml.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/atom+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, log_format: str, *args: Any) -> None:
        """Route request logging through the module logger instead of stderr."""
        log.info("%s - %s", self.address_string(), log_format % args)


def serve(feeds: list[dict[str, str]], config: ServeConfig) -> None:
    """Run the on-demand HTTP feed server until interrupted."""
    server = FeedServer(feeds, config, FeedHandler)
    log.info(
        "Serving %d feed(s) on http://%s:%d (ttl=%ds)",
        len(feeds),
        config.host,
        config.port,
        config.ttl,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# ── CLI ────────────────────────────────────────────────────────────────────────

CHECK_PREVIEW_ITEMS = 5
CHECK_DESCRIPTION_PREVIEW_LENGTH = 150
DEFAULT_SERVE_HOST = "0.0.0.0"
DEFAULT_SERVE_PORT = 8002
DEFAULT_SERVE_TTL = 900


def output_filename(feed_cfg: dict[str, str]) -> str:
    """Return a feed's configured output filename, deriving one from its name if unset."""
    name = feed_cfg["name"]
    return feed_cfg.get(
        "output", re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + ".xml"
    )


def check_url(url: str) -> None:
    """Diagnostic: scrape `url` as a blog index and report what crap2feed finds.

    Standalone command — no config file or output directory needed. Nothing
    is written to disk; this only prints what generate_feed() would produce.
    """
    articles, used_strategy = scrape_index(url, max_items=CHECK_PREVIEW_ITEMS)
    if not articles:
        log.error("No articles found at %s", url)
        log.error(
            "crap2feed could not find any post links (or a __NEXT_DATA__ post "
            "list) on this page."
        )
        sys.exit(1)

    print(f"\nFound {len(articles)} article(s) (showing up to {CHECK_PREVIEW_ITEMS}):")
    print(f"Index strategy: {used_strategy}\n")
    for i, a in enumerate(articles, 1):
        print(f"{i}. {a.get('title') or '(no title from index page)'}")
        print(f"   {a['url']}")
        if a.get("date_str"):
            print(f"   date (from index): {a['date_str']}")

    print("\nFetching the first article to check metadata extraction...")
    meta = fetch_article_metadata(articles[0])
    if not meta.get("title") and not meta.get("description"):
        log.warning("Could not extract title/description from the article page.")
    else:
        desc = meta.get("description") or "(none)"
        print(f"  title:       {meta.get('title') or '(none)'}")
        print(f"  description: {desc[:CHECK_DESCRIPTION_PREVIEW_LENGTH]}")
        print(
            f"  date:        {meta.get('date') or '(none — feed will use current time)'}"
        )
        print(f"  image:       {meta.get('image') or '(none)'}")

    print("\ncrap2feed can generate a feed for this URL.")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Generate Atom feeds for blogs that don't have one.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        metavar="FILE",
        help="Config file (default: crap2feed.yaml)",
    )
    parser.add_argument(
        "--feed", metavar="NAME", help="Only generate this feed (partial name match)"
    )
    parser.add_argument(
        "--list", action="store_true", help="List configured feeds and exit"
    )
    parser.add_argument(
        "--init", action="store_true", help="Write example config and exit"
    )
    parser.add_argument(
        "--check",
        metavar="URL",
        help=(
            "Test whether crap2feed can find and parse articles at URL, then "
            "exit. No config file or output directory needed."
        ),
    )
    parser.add_argument(
        "--agent",
        choices=["honest", "firefox"],
        default="honest",
        help=(
            "User-Agent to send: 'honest' (default, identifies crap2feed so "
            "site operators can allowlist it) or 'firefox' (spoof a browser)"
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Only log warnings and errors (suppress INFO messages, e.g. for cron)",
    )
    parser.add_argument(
        "--copy",
        metavar="DIR",
        help="Also copy each generated feed file to this directory (e.g. a web server dir)",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help=(
            "Serve feeds on demand over HTTP instead of generating once and "
            "exiting; see settings.serve_host/serve_port/serve_ttl"
        ),
    )
    return parser


def write_feeds(
    feeds: list[dict[str, str]],
    output_dir: Path,
    copy_dir: Path | None,
    max_items: int,
) -> list[str]:
    """Generate each feed once and write it (plus an optional copy) to disk.

    Returns the names of the feeds that failed. Their existing files, if
    any, are left untouched, and the remaining feeds are still processed.
    """
    if copy_dir:
        copy_dir.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []
    cache_path = output_dir / CACHE_FILENAME
    cache = load_cache(cache_path)
    seed_flaresolverr_hosts(cache)
    for feed_cfg in feeds:
        out_path = output_dir / feed_cfg["output"]

        log.info("=== %s ===", feed_cfg["name"])
        try:
            xml = generate_feed(feed_cfg, cache, max_items=max_items)
        except FeedUnavailableError as e:
            log.error("[%s] Feed not updated: %s", feed_cfg["name"], e)
            failed.append(feed_cfg["name"])
            continue
        out_path.write_text(xml, encoding="utf-8")
        log.info("Written: %s", out_path)
        if copy_dir:
            dest_path = copy_dir / feed_cfg["output"]
            shutil.copy2(out_path, dest_path)
            log.info("Copied to: %s", dest_path)
    save_flaresolverr_hosts(cache)
    save_cache(cache_path, cache)
    return failed


def main() -> None:
    """CLI entry point: parse args and generate configured feeds."""
    args = build_parser().parse_args()

    if args.quiet:
        logging.getLogger().setLevel(logging.WARNING)

    if args.agent == "firefox":
        SESSION.headers["User-Agent"] = FIREFOX_USER_AGENT

    if args.check:
        check_url(args.check)
        return

    config_path = Path(args.config)

    if args.init:
        config_path.write_text(EXAMPLE_CONFIG)
        print(f"Example config written to {config_path}")
        return

    config = load_config(config_path)
    settings = config.get("settings", {})
    max_items = settings.get("max_items", 20)
    output_dir = Path(settings.get("output_dir", "."))
    FLARESOLVERR.url = settings.get("flaresolverr_url") or None

    feeds = config.get("feeds", [])
    if not feeds:
        log.error("No feeds defined in %s", config_path)
        sys.exit(1)
    for feed_cfg in feeds:
        feed_cfg["output"] = output_filename(feed_cfg)

    # Filter by --feed
    if args.feed:
        needle = args.feed.lower()
        feeds = [
            f
            for f in feeds
            if needle in f["name"].lower() or needle in f["url"].lower()
        ]
        if not feeds:
            log.error("No feed matching '%s'", args.feed)
            sys.exit(1)

    if args.list:
        for f in feeds:
            print(f"  {f['name']:<40}  {f['url']}")
            print(f"  {'':40}  -> {output_dir / f['output']}")
        return

    output_dir.mkdir(parents=True, exist_ok=True)

    if args.serve:
        serve_config = ServeConfig(
            output_dir=output_dir,
            cache_path=output_dir / CACHE_FILENAME,
            max_items=max_items,
            ttl=settings.get("serve_ttl", DEFAULT_SERVE_TTL),
            host=settings.get("serve_host", DEFAULT_SERVE_HOST),
            port=settings.get("serve_port", DEFAULT_SERVE_PORT),
        )
        serve(feeds, serve_config)
        return

    copy_dir = Path(args.copy) if args.copy else None
    failed = write_feeds(feeds, output_dir, copy_dir, max_items)
    if failed:
        log.error(
            "%d of %d feed(s) failed: %s", len(failed), len(feeds), ", ".join(failed)
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
