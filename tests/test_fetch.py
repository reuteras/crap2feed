"""Tests for the network layer of crap2feed.py, using real HTTP on localhost.

These cover the security invariants listed in AGENTS.md (redirects are checked
before they are followed, and response size is capped during the download),
plus retries and the FlareSolverr fallback. Nothing here leaves the machine:
a "different host" is a second local server, since the port is part of the
netloc that crap2feed compares.
"""

import json
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import requests

from crap2feed import (
    FETCH_ERRORS,
    HONEST_USER_AGENT,
    MAX_REDIRECTS,
    RETRY_TOTAL,
    FlareSolverrState,
    fetch,
    fetch_json,
)

CHUNK = b"x" * 65536
ENDLESS_BODY_CHUNKS = 1024  # 64 MB: far more than socket buffers can hold
TEST_SIZE_LIMIT = 200_000
RETRY_AFTER_SECONDS = 7


class LocalSite(ThreadingHTTPServer):
    """A local server with configurable responses that logs what it was asked."""

    def __init__(self) -> None:
        """Listen on a free localhost port."""
        super().__init__(("127.0.0.1", 0), LocalHandler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        # Each path has a list of (status, headers, body) answers, used in
        # order; the last one is repeated. A body of None never seems to end.
        self.routes: dict[str, list[tuple[int, dict[str, str], bytes | None]]] = {}
        self.requested: list[str] = []
        self.user_agents: list[str | None] = []
        self.posted: list[Any] = []
        self.chunks_sent = 0

    def add(
        self,
        path: str,
        body: bytes | None = b"",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Queue an answer for `path`."""
        self.routes.setdefault(path, []).append((status, headers or {}, body))


class LocalHandler(BaseHTTPRequestHandler):
    """Answers requests from the routes of its LocalSite."""

    server: LocalSite

    def do_GET(self) -> None:
        """Log the request and send the next answer for its path."""
        self.server.requested.append(self.path)
        self.server.user_agents.append(self.headers.get("User-Agent"))
        answers = self.server.routes.get(self.path, [(404, {}, b"")])
        status, headers, body = answers.pop(0) if len(answers) > 1 else answers[0]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if body is not None:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body is not None:
            self.wfile.write(body)
            return
        try:
            for _ in range(ENDLESS_BODY_CHUNKS):
                self.wfile.write(CHUNK)
                self.server.chunks_sent += 1
        except OSError:
            pass  # The client hung up, as it should.

    def do_POST(self) -> None:
        """Log the JSON payload, then answer like a GET."""
        length = int(self.headers["Content-Length"])
        self.server.posted.append(json.loads(self.rfile.read(length)))
        self.do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        """Keep test output quiet."""


@pytest.fixture
def make_site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[], LocalSite]]:
    """Return a function that starts a LocalSite, stopped after the test."""
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1")
    running: list[tuple[LocalSite, threading.Thread]] = []

    def start() -> LocalSite:
        server = LocalSite()
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        running.append((server, thread))
        return server

    yield start
    for server, thread in running:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture
def blog(make_site: Callable[[], LocalSite]) -> LocalSite:
    """Run the site that crap2feed is asked to fetch from."""
    return make_site()


@pytest.fixture
def flaresolverr(
    make_site: Callable[[], LocalSite], monkeypatch: pytest.MonkeyPatch
) -> LocalSite:
    """Run a fake FlareSolverr and configure crap2feed to use it."""
    server = make_site()
    state = FlareSolverrState(url=f"{server.url}/v1")
    monkeypatch.setattr("crap2feed.FLARESOLVERR", state)
    return server


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the waits between retries instead of actually waiting."""
    recorded: list[float] = []
    monkeypatch.setattr("urllib3.util.retry.time.sleep", recorded.append)
    return recorded


def solved(html: Any) -> bytes:
    """Return a successful FlareSolverr answer containing `html`."""
    return json.dumps({"status": "ok", "solution": {"response": html}}).encode()


def test_fetch_parses_page_and_identifies_honestly(blog: LocalSite) -> None:
    """A plain fetch returns the parsed page and sends the honest User-Agent."""
    blog.add("/blog", b"<title>Hello</title>")
    title = fetch(f"{blog.url}/blog").title
    assert title is not None
    assert title.string == "Hello"
    assert blog.user_agents == [HONEST_USER_AGENT]


class TestRedirects:
    """Tests for the hop-by-hop redirect handling."""

    def test_same_host_redirect_is_followed(self, blog: LocalSite) -> None:
        """A relative redirect on the same host works."""
        blog.add("/old", status=301, headers={"Location": "/new"})
        blog.add("/new", b'{"moved": true}')
        assert fetch_json(f"{blog.url}/old") == {"moved": True}

    @pytest.mark.parametrize("first_hop", ["/direct", "/via-same-host"])
    def test_cross_host_redirect_never_reaches_target(
        self, blog: LocalSite, make_site: Callable[[], LocalSite], first_hop: str
    ) -> None:
        """The other host must not get a request at all, on any hop."""
        internal = make_site()
        internal.add("/secret", b"internal data")
        blog.add("/via-same-host", status=302, headers={"Location": "/direct"})
        blog.add("/direct", status=302, headers={"Location": f"{internal.url}/secret"})
        with pytest.raises(ValueError, match="refused cross-host redirect"):
            fetch(f"{blog.url}{first_hop}")
        assert internal.requested == []

    def test_redirect_loop_is_abandoned(self, blog: LocalSite) -> None:
        """A page redirecting to itself is given up on after MAX_REDIRECTS."""
        blog.add("/loop", status=302, headers={"Location": "/loop"})
        with pytest.raises(ValueError, match="too many redirects"):
            fetch(f"{blog.url}/loop")
        assert len(blog.requested) == MAX_REDIRECTS


class TestSizeLimit:
    """The limit must apply during the download, not after it."""

    def test_direct_download_is_aborted(
        self, blog: LocalSite, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An endless page is dropped long before it has all been sent."""
        monkeypatch.setattr("crap2feed.MAX_RESPONSE_BYTES", TEST_SIZE_LIMIT)
        blog.add("/huge", None)
        with pytest.raises(ValueError, match="exceeded"):
            fetch(f"{blog.url}/huge")
        assert blog.chunks_sent < ENDLESS_BODY_CHUNKS

    def test_flaresolverr_download_is_aborted(
        self,
        blog: LocalSite,
        flaresolverr: LocalSite,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The same goes for a page delivered through FlareSolverr."""
        monkeypatch.setattr("crap2feed.MAX_RESPONSE_BYTES", TEST_SIZE_LIMIT)
        blog.add("/huge", status=403)
        flaresolverr.add("/v1", None)
        with pytest.raises(ValueError, match="exceeded"):
            fetch(f"{blog.url}/huge")
        assert flaresolverr.chunks_sent < ENDLESS_BODY_CHUNKS


class TestRetries:
    """Tests for retry/backoff on transient errors."""

    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
    def test_transient_error_is_retried(
        self, blog: LocalSite, sleeps: list[float], status: int
    ) -> None:
        """One bad answer followed by a good one succeeds, honoring Retry-After."""
        retry_after = {"Retry-After": str(RETRY_AFTER_SECONDS)}
        blog.add("/blog", status=status, headers=retry_after)
        blog.add("/blog", b"[]")
        assert fetch_json(f"{blog.url}/blog") == []
        assert sleeps == [RETRY_AFTER_SECONDS]

    def test_gives_up_with_growing_waits(
        self, blog: LocalSite, sleeps: list[float]
    ) -> None:
        """A site that stays down raises one of FETCH_ERRORS after the retries."""
        blog.add("/blog", status=503)
        with pytest.raises(FETCH_ERRORS):
            fetch(f"{blog.url}/blog")
        assert len(blog.requested) == 1 + RETRY_TOTAL
        waits = [s for s in sleeps if s]
        assert waits
        assert waits == sorted(set(waits))

    def test_permanent_error_is_not_retried(self, blog: LocalSite) -> None:
        """A 404 fails at once."""
        with pytest.raises(requests.HTTPError, match="404"):
            fetch(f"{blog.url}/gone")
        assert blog.requested == ["/gone"]


class TestFlareSolverr:
    """Tests for the FlareSolverr fallback."""

    def test_403_falls_back_and_host_is_remembered(
        self, blog: LocalSite, flaresolverr: LocalSite
    ) -> None:
        """Only the first page on a host costs a direct request."""
        blog.add("/one", status=403)
        flaresolverr.add("/v1", solved("<title>Solved</title>"))
        for path in ("/one", "/two"):
            title = fetch(f"{blog.url}{path}").title
            assert title is not None
            assert title.string == "Solved"
        assert blog.requested == ["/one"]
        assert [p["url"] for p in flaresolverr.posted] == [
            f"{blog.url}/one",
            f"{blog.url}/two",
        ]

    def test_other_errors_do_not_fall_back(
        self, blog: LocalSite, flaresolverr: LocalSite
    ) -> None:
        """A 404 is final even with FlareSolverr configured."""
        with pytest.raises(requests.HTTPError, match="404"):
            fetch(f"{blog.url}/gone")
        assert flaresolverr.posted == []

    def test_403_without_flaresolverr_is_an_error(self, blog: LocalSite) -> None:
        """Nothing is retried when no FlareSolverr is configured."""
        blog.add("/blog", status=403)
        with pytest.raises(requests.HTTPError, match="403"):
            fetch(f"{blog.url}/blog")
        assert blog.requested == ["/blog"]

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            (b"not json", ValueError),
            (b"[]", TypeError),
            (b'{"status": "error", "message": "timeout"}', ValueError),
            (solved(["not", "a", "string"]), TypeError),
        ],
    )
    def test_bad_answers_raise_fetch_errors(
        self,
        blog: LocalSite,
        flaresolverr: LocalSite,
        answer: bytes,
        error: type[Exception],
    ) -> None:
        """Malformed answers raise something that callers catch."""
        assert issubclass(error, FETCH_ERRORS)
        blog.add("/blog", status=403)
        flaresolverr.add("/v1", answer)
        with pytest.raises(error):
            fetch(f"{blog.url}/blog")
