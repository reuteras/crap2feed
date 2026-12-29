# Changelog

<!-- markdownlint-configure-file {"MD024": {"siblings_only": true}} -->

Notable changes to crap2feed, newest first. Each version is also published
as a GitHub release tagged `vX.Y.Z`.

The **Hall of shame** lists sites that used to publish a working RSS/Atom
feed, dropped it, and are the reason crap2feed needed a new scraping
strategy.

## 0.6.1 — 2026-12-29

### Fixed

- One article page with unusual JSON-LD, like `"@type": null` or a headline
  that isn't text, no longer ends the whole run. Such values are ignored,
  and the page's Open Graph tags or text are used in their place. Before,
  crap2feed crashed, the feeds after it weren't updated, and the cache
  wasn't saved.
- The same goes for extremely nested JSON, on an article or index page.
- An empty config file, or one with nothing under `settings:` or `feeds:`,
  no longer ends in a Python traceback. If there are no feeds, crap2feed
  says so.

## 0.6.0 — 2026-12-28

### Changed

- When a blog's index can't be fetched (a 404, for example) or no articles
  are found on it, the feed's existing `.xml` file and its `--copy` copy are
  kept. Before, both were overwritten with an empty feed.
- crap2feed now exits with status 1 if any feed failed, after processing
  all of them, and logs which ones. Before, it exited with 0. Commands
  chained after it with `&&` won't run when a feed has failed.
- `--serve` answers with a 502 when a feed can't be regenerated, so feed
  readers show an error. Before, it was a 200 with an empty feed. A failed
  feed is retried once per `serve_ttl`, not on every request.

### Fixed

- If fetching an article page fails, its incomplete metadata is no longer
  cached, so the next run tries again.

## 0.5.0 — 2026-12-25

### Added

- The index strategy that found a feed's articles is now always shown:
  `--check` prints an `Index strategy:` line, and the
  `Found N articles` log line names it. Before, it was only logged when
  it was something other than the default `anchors`.
- `examples/my-crap2feed.yaml` includes the Kali Linux blog. Its pages still
  advertise `https://www.kali.org/rss.xml`, but that URL returned a 404 on
  2026-12-25.

### Changed

- The separate `Using '...' index strategy` log line is gone. Its
  information is now part of the `Found N articles` line.

## 0.4.1 — 2026-11-26

### Fixed

- When a page crap2feed expected to be HTML turns out to be an XML
  document, it now logs a warning naming the feed, the URL and the XML
  root element. Before, it printed only bs4's generic
  `XMLParsedAsHTMLWarning`, which named a line in `crap2feed.py` and not
  the site. If the root element is `<rss>`, `<feed>` or `<rdf:RDF>`, the
  warning adds that the site may publish a feed again.

## 0.4.0 — 2026-11-19

### Added

- New `article_cards` index strategy for blogs whose posts live at the site
  root instead of under the index's own path, like `/<slug>/` next to a
  `/blog/` index. It takes the heading link (`<h2><a href>`) of each
  `<article>` element on the index page and ignores the category/tag chips
  inside the card. The date comes from the card's `<time datetime>`. It is
  tried after `nextdata` and before `anchors_relaxed`. Before this change,
  `anchors_relaxed` picked the `/tag/` links on such pages instead of the
  posts. Existing feeds keep the strategy remembered in their cache.
- ntop (`https://www.ntop.org/blog/`) added to `examples/my-crap2feed.yaml`.

### Hall of shame

- **ntop** — `https://www.ntop.org/blog/`. The blog used to have its
  feed at the standard `https://www.ntop.org/feed/`. The Wayback Machine
  recorded it answering 200 as late as 2026-10-08. After a site relaunch,
  `/feed/` returns 404, and so do `/blog/feed/`, `/rss.xml`, `/feed.xml`
  and `/index.xml`. No `<link rel="alternate">` for RSS/Atom is left on the
  page. The new site does find room to advertise a Markdown copy of the
  blog index for LLMs (`/blog/index.html.md`, plus `/llms.txt`), but nothing
  for feed readers. Noticed 2026-11-19.

## 0.3.0 — 2026-11-06

### Added

- New `eds_sheet` index strategy for sites on Adobe Experience Manager Edge
  Delivery Services. These sites ship an empty page shell and load their
  post list client-side from a same-host JSON "sheet" index
  (`/<section>-index.json` or `/query-index.json`). crap2feed now reads that
  index directly. Like `public_json`, the strategy is remembered per feed,
  so later runs fetch only the JSON and skip the HTML page.
- Dates for these posts come from the index's `publishedDate`. The article
  pages' `published-time` meta tag is the last republish time, not when the
  post was actually published.
- Infoblox (`https://www.infoblox.com/blog`) added to
  `examples/my-crap2feed.yaml`.

### Hall of shame

- **Infoblox** — `https://www.infoblox.com/blog`. It used to run on
  WordPress with a normal RSS feed at `/blog/feed/` (old
  `blogs.infoblox.com/feed/` links still redirect there). After moving to
  Edge Delivery Services, `/blog/feed` returns 404. The leftover WordPress
  `/feed/` still returns valid RSS but has no items, so feed readers see a
  feed that looks fine and never updates. The 1,880 posts are now only in
  `/blog-index.json`. Noticed 2026-11-06.
