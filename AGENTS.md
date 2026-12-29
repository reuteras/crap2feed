# AGENTS.md

Guidance for AI coding agents working in this repository. Human-facing docs
are in [README.md](README.md).

## Project shape

- `crap2feed.py` is the entire application: a single flat module (not a
  package). CLI entry point is `main()`, wired up via
  `[project.scripts] crap2feed = "crap2feed:main"` and
  `[tool.setuptools] py-modules = ["crap2feed"]` in `pyproject.toml`. Don't
  turn this into a package (`crap2feed/__init__.py` etc.) without updating
  both of those.
- `crap2feed.yaml` (user config) and `feeds/` (generated output +
  `.crap2feed_cache.json`) are gitignored and only exist locally/at runtime.
  Don't assume they exist; `load_config` creates an example config if
  missing.
- `.crap2feed_cache.json`'s top level is keyed by feed name, but also holds
  one reserved key, `CACHE_HOSTS_KEY` (`"__hosts__"`), for FlareSolverr host
  state. Each per-feed dict is keyed by article URL, but also holds one
  reserved key, `CACHE_META_KEY` (`"__meta__"`), for that feed's remembered
  index strategy. Both reserved keys deliberately reuse the existing
  `dict[str, dict[str, str]]` shape rather than needing a schema change —
  see "Remembering how to reach a site" below. Anything that iterates feed
  names or article URLs in the cache must skip these keys (see the stale-
  entry cleanup in `generate_feed`).
- `tests/test_crap2feed.py` covers the pure-logic functions (date
  parsing/formatting, XML escaping, `__NEXT_DATA__` scoring, anchor
  scraping, Atom rendering) with stdlib-free unit tests via pytest — a
  deliberate dev dependency, not one added speculatively (see dependency
  policy below). It also covers how failed feeds are handled, with `fetch`
  replaced by a fake. `tests/test_fetch.py` covers `fetch` itself (redirects,
  size limit, retries, FlareSolverr) with real HTTP against servers on
  localhost; tests must never contact anything else. `tests/test_sites.py`
  covers strategy order and memoization, article metadata, config and cache,
  with only `_fetch_direct_bytes` replaced, so it can assert exactly which
  URLs are requested. Run with
  `uv run pytest`. CI runs the same tests in the `test` job of
  `.github/workflows/linter.yml`, which the required "Checks passed" check
  depends on.
- CLI argument parsing lives in `build_parser()`, separate from `main()`,
  purely to stay under ruff's `PLR0915` (too-many-statements) limit — `main()`
  was already close to the ceiling before `--quiet`/`--copy` pushed it over.
  If you add another flag, add it to `build_parser()`, not inline in
  `main()`.
- All logging goes to `stderr` (`logging.basicConfig(..., stream=sys.stderr)`
  at import time) — `> /dev/null` alone never silences it. `--quiet` raises
  the *root* logger to `WARNING` at the top of `main()`; `log =
  logging.getLogger("crap2feed")` is a child logger with no level of its own,
  so it inherits whatever the root is set to. Don't set the level on `log`
  directly for this — that would only affect this one module's logger, not
  any other loggers that might exist.

## Before committing changes to crap2feed.py

Run all four; the project's mypy/ruff config is strict on purpose:

```sh
uv run ruff check .
uv run ruff format .
uv run mypy crap2feed.py
uv run pytest
```

- Every function must have full type annotations (`disallow_untyped_defs`,
  `disallow_incomplete_defs` are on) and a docstring (ruff `D` rules,
  Google convention). `ruff check` has `fix = true`, so it will
  auto-fix what it can — review the diff, don't just trust it blindly.
  `E501` (line length) is intentionally ignored; `ruff format` is the
  source of truth for layout.
- Avoid magic numbers in comparisons (`PLR2004`) — pull them into a named
  `UPPER_CASE` constant near the function that uses them, as done for
  `MIN_SLUG_LENGTH`, `MIN_LINK_TEXT_LENGTH`, etc.
- `lint.select` includes `EXE`, `DTZ`, `FURB`, `BLE`, and `TRY004` because
  super-linter v9's bundled ruff enforces them in CI; keeping them in
  `pyproject.toml` makes the pinned local ruff fail the same way. For
  `BLE001`, catch `FETCH_ERRORS` (`requests.RequestException`,
  `ValueError`, `TypeError`, `ParserRejectedMarkup`) around fetches of remote content
  rather than a bare `Exception` — and make sure anything that parses an
  untrusted response raises one of those (see `fetch_via_flaresolverr`'s
  shape checks, which raise `TypeError` per `TRY004`) instead of e.g.
  `AttributeError`. `parse_date` tries the
  one `%z` format inline before the naive `DATE_FORMATS` so every
  `strptime` result is timezone-aware (`DTZ007`).
- `bs4`, `requests`, and `yaml` are covered by `ignore_missing_imports`
  overrides in `[tool.mypy]` rather than `types-*` stub packages — keep it
  that way (see dependency policy below) rather than adding stub
  dependencies to make mypy quieter. `urllib3` ships its own inline types
  (`py.typed`), so it doesn't need an override.

## Versioning and releases

Every change that affects behavior or packaging gets a version bump in
`pyproject.toml` (`[project] version`), then `uv lock` so `uv.lock` agrees.
Pure docs/CI changes and Dependabot dependency bumps don't need one. Use
semantic versioning on the `0.x` line: a new index strategy or other
feature bumps the minor version, and a fix bumps the patch version.
`HONEST_USER_AGENT` reads the version from the installed package metadata,
so don't hardcode the version anywhere else.

Each version gets an entry at the top of `CHANGELOG.md` and a GitHub
release tagged `vX.Y.Z` whose notes are that entry
(`gh release create vX.Y.Z --title vX.Y.Z --notes-file <entry>`). Tag and
release only after the commit is on `main` and CI is green.

When a version adds support for a site that *used to* publish a working
RSS/Atom feed and dropped it, name the site in the entry's
"Hall of shame" section. Say what the feed used to be, what replaced it,
and when this was noticed. Keep it factual: the site, the URL, what broke.

## Dependency policy

Default to stdlib. Adding a new third-party dependency should be a
deliberate choice, not a convenience:

- Runtime deps (`beautifulsoup4`, `pyyaml`, `requests`, `urllib3`) and dev
  deps (`ruff`, `mypy`, `pytest` in `[dependency-groups] dev`) are declared
  with `>=` floors in `pyproject.toml`; `uv.lock` is the actual pin and must
  stay committed and in sync (`uv sync --dev` after any manifest change).
  `urllib3` is declared directly (not left as an implicit transitive dep
  of `requests`) because `crap2feed.py` imports `urllib3.util.retry.Retry`
  directly, for the retry/backoff adapter — don't rely on a package you
  import only being present transitively.
- `pytest` was a deliberate addition (see Tests below), not a speculative
  one. Don't add `types-*` stub packages, additional test plugins, or other
  tooling speculatively on top of it — if a task needs one, say so
  explicitly rather than installing it silently.
- Match `ruff`'s floor in `[dependency-groups]` to the version pinned in
  `.pre-commit-config.yaml` when bumping either one, so local runs,
  `uv run`, and the pre-commit hook stay consistent.
- `--serve` and the FlareSolverr fallback added no new dependencies — the
  HTTP server is stdlib `http.server`/`threading`, and FlareSolverr's API is
  called with the already-present `requests`. Keep it that way; don't reach
  for a web framework for `--serve`.
- `Dockerfile` pins `ghcr.io/astral-sh/uv:0.12.23` by exact tag (no
  `latest`) for the `uv` binary used only in the build stage, matching the
  no-version-ranges pinning discipline used everywhere else. The runtime
  stage copies just `/app/.venv` and `crap2feed.py` out of the build stage —
  no `uv`/pip in the final image at all. Bump the pinned `uv` tag
  deliberately (same review lens as any other dependency bump), not as a
  drive-by edit.

## Index-scraping strategies, tried in order until one works

`scrape_index` tries `scrape_index_anchors` first (the original strategy:
walk `<a href>` tags on the index page, requiring each link to live under
the index page's own path). If that finds nothing —
e.g. security.apple.com/blog, a Next.js app whose post list is rendered
entirely client-side from JSON, with no `<a href>` markup for posts
anywhere in the raw HTML — it falls back to `scrape_index_nextdata`, which
parses the `__NEXT_DATA__` script tag's JSON and recursively searches it
(`find_nextdata_post_lists`) for a list of dicts that look like post
entries (has a title-like key from `NEXTDATA_TITLE_KEYS` and a link-like
key from `NEXTDATA_LINK_KEYS`), then picks the best-scoring candidate
(`score_nextdata_post_list`, biased toward lists that also carry date/
description keys — a site's JSON can embed more than one dict-list shape,
e.g. related posts alongside the full index). If that also finds nothing,
it tries `scrape_index_article_cards` (`INDEX_STRATEGY_ARTICLE_CARDS`) —
e.g. `www.ntop.org/blog/`, whose posts all live at the site root
(`/<slug>/`), so no post link is under the index's path *and* each post has
its own first path segment (which makes `anchors_relaxed` pick the
`/tag/` links instead). It takes only the first heading link
(`h1`–`h6 > a[href]`) inside each `<article>` element, same-host and
same-scheme only, with the date from a `<time datetime>` in the card (else
a `DATE_RE` match in the card's own text — not `find_date_near`, which can
walk up past the card into a neighbour's date). It needs at least
`MIN_ARTICLE_CARDS` cards, so a lone `<article>` on an ordinary page doesn't
count. If that also finds nothing, it falls back to
`scrape_index_anchors_relaxed` —
e.g. themittenmac.com/blog, whose index lives at `/blog` but every article
lives under the sibling path `/blogs/<slug>`, so no link on the index page
is ever nested under the index's own path. This strategy walks the same
`<a href>` tags without requiring path nesting, but to avoid mistaking
scattered nav/footer links (on sites that render full navigation in raw
HTML) for articles, it groups same-host candidate links by their first
path segment and keeps only the single largest group, and only if that
group has at least `MIN_RELAXED_GROUP_SIZE` members. If that also finds
nothing, it falls back to `scrape_index_public_blog_json`, which fetches a
conventional same-host `/bin/blog/blog-index.json` (`PUBLIC_BLOG_INDEX_PATH`)
— a *different URL* from the blog's HTML page entirely, unlike the other
strategies which all parse the one page already fetched for `soup`.

`scrape_index_obsidian_publish` (`INDEX_STRATEGY_OBSIDIAN`, tried after
`anchors_relaxed`, before `public_json`) handles Obsidian Publish sites —
e.g. chomp.ie/Blog+Posts/ — whose HTML is a bare app shell with no post
links at all. It reads `window.siteInfo` (`uid`, content `host`,
`customurl`) from that shell, fetches the JSON note listing at
`https://<host>/cache/<uid>`, and keeps the `.md` notes under the index
URL's folder (all notes if the index is the site root). Article URLs are
rebuilt on the blog's own host the way Publish does it (spaces → `+`, rest
percent-encoded, `.md` dropped, under the `customurl` path prefix or the
`publish.obsidian.md/<site>/` segment — see `obsidian_site_prefix`). The
listing has no dates, and the article pages are the same app shell (title
`"<note> - <site name>"`, no description), so each article also carries a
`markdown_url` (`https://<host>/access/<uid>/<path>.md`) and
`fetch_article_metadata` reads the raw markdown via `parse_markdown_metadata`
instead of the HTML: frontmatter `title`/`description`/`date`, else a date
on an early line mentioning "publish"/"date", and the first prose paragraph.
Notes with no date anywhere (common — `Last-Modified` on `/access/` is the
whole site's last republish, so it's deliberately not used) get the current
time like any other undated article.

`scrape_index_eds_sheet` (`INDEX_STRATEGY_EDS_SHEET`, tried last, after
`public_json`) handles Adobe Experience Manager Edge Delivery Services
sites — e.g. infoblox.com/blog, which moved there from WordPress and
dropped its RSS feed (`/blog/feed` now 404s, and the leftover WordPress
`/feed/` is a valid but permanently empty RSS document). The HTML is an
empty `content-listing` block shell; the post list is fetched
client-side from a same-host sheet JSON (`{"data": [{path, title,
description, publishedDate, ...}], ":type": "sheet"}`). `eds_index_urls`
tries `/<first-path-segment>-index.json` then `/query-index.json`; only
rows whose `path` sits under the blog URL's path are kept. Dates are Unix
epoch seconds. EDS article pages' `published-time` meta tag is the last
*republish* time, not the post date, so these articles carry
`TRUST_INDEX_DATE_KEY` and `generate_feed` won't let the article page's
date override the index date.

Like `public_json`, the EDS strategy fetches its own URL instead of parsing
the HTML `soup`. Both are registered in `JSON_INDEX_STRATEGIES`, and
`scrape_index` handles every strategy in that dict the same way. A new
fetch-its-own-URL strategy belongs there too, not as another special case.

Each strategy is deliberately generic (keyed off shape-matching — presence
of `__NEXT_DATA__`, a JSON list of dicts with title/url/date-ish keys, or
(for `scrape_index_anchors_relaxed`) a large-enough group of same-host
links sharing a first path segment — not any site-specific string), since
more than one "crap blog" can share the same rendering/CMS/site-structure
pattern. If you add another strategy for some other pattern, follow the
same shape: a function returning `list[dict[str, str]]`
with `{url, title, date_str}` (optionally `description`), tried only when
the earlier strategies come up empty, not merged with them. Also add its
name as an `INDEX_STRATEGY_*` constant and teach `scrape_index`'s ordering
logic about it (see below) — don't let a new strategy bypass the memoization.

### Remembering how to reach a site

Every new strategy added here is a strategy every *already-working* site
also pays to skip past on every single run, and (worse) a strategy that
fetches its own URL — like `scrape_index_public_blog_json` — costs a real
extra HTTP request on every run for a site that only ever works that way.
To keep that a one-time cost instead of a permanent tax:

- `generate_feed` reads the feed's last-known strategy from
  `feed_cache[CACHE_META_KEY]["index_strategy"]` and passes it to
  `scrape_index` as `known_strategy`. `scrape_index` tries that strategy
  first; only if it comes up empty (site changed layout, or this is the
  first run and there's no known strategy yet) does it fall back to probing
  all strategies in the default order. Whichever strategy actually produced
  articles is written back to the cache.
- Critically, when `known_strategy` is one of `JSON_INDEX_STRATEGIES`
  (`public_json`, `eds_sheet`), `scrape_index` tries it *before* fetching
  the blog's HTML page at all —
  since that strategy doesn't use the HTML `soup`, a site known to need it
  costs exactly one request per run (the JSON fetch), not two (HTML fetch
  that goes nowhere, plus the JSON fetch). Preserve this ordering if you
  touch `scrape_index`; don't reintroduce an unconditional `fetch(blog_url)`
  at the top of the function.
- The same problem exists for FlareSolverr: `FLARESOLVERR.hosts` (in-memory,
  see below) is now mirrored into `cache[CACHE_HOSTS_KEY]` via
  `seed_flaresolverr_hosts`/`save_flaresolverr_hosts`, called around
  `load_cache`/`save_cache` in both `write_feeds` and `FeedServer`. Without
  this, a host discovered to need FlareSolverr would rediscover that fact
  (one wasted direct request that 403s) on every fresh process — e.g. every
  cron invocation — forever, instead of just the first time.

## Remote content is untrusted — security invariants in fetch()/scrape_index()

crap2feed fetches attacker-reachable content (any blog in the config can
serve a compromised or hostile index page), and that content directly
influences what other URLs get fetched next. Do not weaken any of these
without understanding why they're there:

- `scrape_index_anchors` only queues links whose scheme is `http`/`https`
  and whose `netloc` matches the configured blog's host. Without this, a
  malicious index page can plant a same-path link (`/blog/whatever`)
  pointing at a completely different host — internal services, cloud
  metadata endpoints, etc. — and crap2feed would fetch it as if it were an
  article. `scrape_index_nextdata`/`nextdata_item_to_article` apply the
  same same-host/same-scheme check to URLs built from `__NEXT_DATA__`
  JSON — that JSON is just as untrusted as the HTML it's embedded in.
- The one deliberate cross-host exception is Obsidian Publish: the note
  listing and markdown live on Obsidian's content host, not the blog's.
  `parse_obsidian_siteinfo` only accepts a `host` that fully matches
  `OBSIDIAN_HOST_RE` (`publish-N.obsidian.md`) and a 32-hex-char `uid`, so
  a hostile index page can at most point crap2feed at Obsidian's own
  servers, never at an arbitrary/internal host. Article URLs are still
  built on the blog's own host. Don't loosen that regex (e.g. to any
  `*.obsidian.md` or to whatever `host` the page names).
- `fetch()` calls `SESSION.get(..., allow_redirects=False)` and resolves
  redirects itself, checking the `Location` header's host __before__
  issuing the next request. This was originally written with
  `allow_redirects=True` plus a check on `r.url` *after* the call returned
  — that looks equivalent but isn't: `requests` had already completed the
  full request to the redirect target by the time the check ran. Verified
  with a local test server acting as the "internal" redirect target: with
  `allow_redirects=True` it received and answered the request before the
  post-hoc check discarded the result; with the manual hop-by-hop version
  it never received a request at all. If you touch redirect handling here,
  re-verify the same way — a check that runs after the network call is not
  a mitigation.
- `fetch()` streams the response body and aborts once it exceeds
  `MAX_RESPONSE_BYTES` (10 MB), so a hostile/huge page can't exhaust
  memory.
- Remote JSON is decoded with `parse_json()`, never `json.loads()` directly:
  it turns the `RecursionError` from extremely nested input into a
  `ValueError`, which `FETCH_ERRORS` covers. Check the type of every value
  taken from it (`text_or_empty()` for strings), and don't walk it
  recursively. An exception outside `FETCH_ERRORS` ends the run for all
  feeds, not only the hostile one.
- `xml_escape()` strips XML-illegal control characters before entity-
  escaping, since remote titles/descriptions can contain anything.
- The default `User-Agent` (`HONEST_USER_AGENT`) is built from the
  installed package version via `importlib.metadata.version("crap2feed")`,
  not a hardcoded string — don't duplicate the version number from
  `pyproject.toml` here. `--agent firefox` swaps in `FIREFOX_USER_AGENT`
  for sites that block non-browser UAs.
- Retries/backoff live on the `HTTPAdapter` via `urllib3.util.retry.Retry`
  (`RETRY_TOTAL`, `RETRY_BACKOFF_FACTOR`, `RETRY_STATUS_FORCELIST`,
  `respect_retry_after_header=True`) in `build_session()`, not hand-rolled
  — prefer extending the `Retry` config over adding a manual retry loop.
- `fetch()` dispatches to `_fetch_direct()` first, falling back to
  `fetch_via_flaresolverr()` only on a 403 when `FLARESOLVERR.url` is set
  (from `settings.flaresolverr_url`). `FLARESOLVERR.hosts` remembers which
  hosts needed it so later requests skip the doomed direct attempt —
  this now persists across process restarts too, via the on-disk cache
  (see "Remembering how to reach a site" above), not just within one run.
  __This is the one place that knowingly loses a safety property above__:
  FlareSolverr resolves redirects itself inside its own headless browser and
  only hands back the final HTML, so the same-host redirect check in
  `_fetch_direct()` never runs for FlareSolverr-routed requests. Enabling
  FlareSolverr for a host means trusting FlareSolverr's own egress/redirect
  handling for it — acceptable for a self-hosted tool with a fixed, known
  blog list, but don't extend the fallback to anything beyond a plain 403
  (e.g. don't start sniffing response bodies for Cloudflare challenge markup)
  without re-thinking this tradeoff. `fetch_via_flaresolverr` still applies
  the same `MAX_RESPONSE_BYTES` cap as `_fetch_direct_bytes`, and for the
  same reason: it streams the POST response (`stream=True` +
  `r.iter_content`) and aborts mid-download once the cap is hit, rather than
  calling `r.json()` — which would force `requests` to buffer the whole body
  into memory before any size check could run. If you touch this function,
  keep the check *during* the download, not after it.
- `FLARESOLVERR` is a small mutable dataclass instance (`FlareSolverrState`),
  not a plain `str | None` module global — `main()` sets `FLARESOLVERR.url`
  as an attribute assignment rather than rebinding a module-level name, so
  it doesn't need (and ruff's `PLW0603` would otherwise flag) a `global`
  statement. `SESSION.headers["User-Agent"]` mutation for `--agent firefox`
  follows the same "mutate an object's attribute, don't rebind the name"
  shape.

## `--serve`: on-demand generation, not a general static file server

`FeedServer` (a `ThreadingHTTPServer`) and `FeedHandler` back the `--serve`
flag. Two things to preserve if you touch this:

- `FeedHandler.do_GET` matches `self.path.lstrip("/")` against
  `feeds_by_output` __exactly__ — it is not a directory listing or general
  file server over `output_dir`. `output_dir` also contains
  `.crap2feed_cache.json` (raw scraped metadata) and, in principle, only the
  configured `output` filenames should ever be reachable over HTTP. Don't
  swap this for `http.server.SimpleHTTPRequestHandler` or similar without
  re-adding that allowlist.
- `FeedServer.feed_locks` is pre-populated for every configured feed at
  construction time, not created lazily on first request — creating a
  `threading.Lock()` lazily (`feed_locks.setdefault(...)`) would itself be a
  race between concurrent request threads for a feed neither has seen yet.
  `cache_lock` is separate and narrower: it only wraps `save_cache()` (the
  shared on-disk JSON write), not feed generation itself, so two different
  feeds regenerating at the same time don't serialize on one lock — only the
  disk write of the shared cache dict does.

- `FeedServer.failed_at` makes a failing feed wait one TTL before the next
  attempt. A failure leaves the output file (and its mtime) untouched, so
  without this every poll of a broken feed would re-scrape the site.

## Failed feeds must stay visible

`generate_feed` raises `FeedUnavailableError` when the index can't be fetched
or yields no articles; it never returns an empty feed. `write_feeds` keeps
the old file, continues, and returns the failed names so `main` can exit 1.
`FeedHandler` turns it into a 502. An empty metadata dict from
`fetch_article_metadata` means the fetch failed, and is never cached.

## Gotchas already hit in this repo

- The original `pyproject.toml` had `readme`/`license`/`classifiers` keys
  placed after `[build-system]` instead of under `[project]` — TOML
  silently let this parse, but setuptools never applied that metadata.
  Keep all `[project]` keys contiguous under the `[project]` header, above
  `[build-system]`, or setuptools will either drop them silently or (once
  `[tool.setuptools]` exists) fail the build outright with an "unknown
  key" error.
- `console_scripts` pointing at `crap2feed.main:main` will fail at runtime
  with `ModuleNotFoundError` — there is no `crap2feed` package or `main`
  submodule, just `crap2feed.py`. The correct target is `crap2feed:main`.
- Verify packaging changes with `uv build` and inspecting the resulting
  wheel (`unzip -l dist/*.whl`), not just `uv sync` — `uv sync` uses an
  editable install and won't catch entry-point or `py-modules` mistakes
  that only surface in a real wheel.
