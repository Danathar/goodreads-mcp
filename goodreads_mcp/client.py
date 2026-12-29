"""Goodreads HTTP client (read-only).

Goodreads has had no public API since Dec 2020, so everything here rides
on five unofficial-but-stable read surfaces, in order of robustness:

  1. Search autocomplete — /book/auto_complete?format=json&q=... (JSON)
  2. Embedded page JSON — book/giveaway pages are Next.js; __NEXT_DATA__
                          carries the full Apollo state. Parse that, not
                          the DOM.
  3. AppSync GraphQL     — page-level __NEXT_DATA__ carries the anonymous
                          API key; the _app bundle carries the endpoint.
                          Answered with the WAF challenge since Dec 2026
                          (#499): graphql() raises GraphQLBlocked, and the
                          tools fall back to page JSON where a page has it.
  4. Scraped HTML        — list_shelves only, and explicitly best-effort:
                          shelf *names* have no structured surface. Don't
                          extend this to anything a surface above covers.
                          While GraphQL is blocked, a GraphQL tool may read
                          the JSON props a Rails page embeds (series_books:
                          /series/{id}, similar_books:
                          /book/similar/{work_id}, #505), never its markup.
                          Only author_books, get_editions and book_lists
                          may read markup, as their pages embed no JSON
                          (author_books: /author/list/{author_id},
                          get_editions: /work/editions/{work_id}).
  5. Shelf RSS feeds   — /review/list_rss/{user_id}?shelf=... (public
                          shelves; structured XML). Answered 404 for every
                          user since Oct 2026 (#421); get_shelf raises
                          ShelfFeedUnavailable. Build nothing new on it.

No auth, no cookies, no writes — this server only reads public data.

House rules (these endpoints are unofficial; be a polite guest):
  * single client, persistent session
  * exponential backoff on 429/503, never shorter than the response's
    Retry-After; a Retry-After above MAX_RETRY_AFTER is raised, not retried
  * a GET whose response stalls past the timeout is sent once more (#574)
  * at most MAX_IN_FLIGHT requests on the wire at once: tool calls run in
    worker threads so the server stays responsive (#92), and this cap is
    what keeps that from turning into a burst of parallel requests
  * no request for a cancelled tool call: once the call is cancelled
    (ToolCall), its thread sends nothing more
  * browser-faithful headers
  * detect AWS WAF JS challenges and fail loudly instead of feeding the
    challenge page to a parser
  * detect a redirect to the sign-in page and fail loudly instead of
    parsing the login form as if it were the page that was asked for
"""

from __future__ import annotations

import contextvars
import email.utils
import html as html_mod
import json
import math
import random
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

BASE = "https://www.goodreads.com"

# How many requests may be on the wire at once. Tool calls run in worker
# threads (server.py, #92), so a client that issues tool calls in parallel
# would otherwise open one Goodreads request per call. Two is well inside what
# a single browser tab does, keeps a pair of parallel calls from serializing,
# and is small enough that a burst of calls queues here instead of at Goodreads.
MAX_IN_FLIGHT = 2

# How often a cancellable call waiting for an in-flight slot looks at its
# cancel flag, in seconds. The wait itself still ends as soon as a slot frees.
_CANCEL_POLL = 0.1

# The longest Retry-After a 429/503 can ask for and still be retried, in
# seconds. A tool call cannot usefully wait minutes, so a response asking for
# more is raised at once: giving up is politer than retrying early (#356).
MAX_RETRY_AFTER = 30.0

# The statuses with which Goodreads asks the client to slow down. `_request`
# backs off on them; once it gives up and raises, a caller must send nothing
# more for that call (#437). `is_rate_limited` is how a caller recognises it.
RATE_LIMIT_STATUSES = (429, 503)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

# --- AppSync GraphQL (Goodreads' backend) --------------------------------
# The web frontend injects its public, read-only API key into page-level
# __NEXT_DATA__, while its _app bundle carries the environment endpoints.
# Resolve both at runtime so key and endpoint rotations self-heal.

# Next.js pages carrying the anonymous key and _app bundle reference, tried in
# order. The first is id-free. The fallback is the `.xml` book page `get_book`
# already reads, which sits outside the WAF; a fixed public book id is neither
# a key nor an endpoint. With a second source, one page moving or turning
# WAF-gated is not an outage for every GraphQL tool (#370).
CONFIG_DISCOVERY_PATH = "/giveaway"
CONFIG_DISCOVERY_FALLBACK_PATH = "/book/show/54493401.xml"
CONFIG_DISCOVERY_PATHS = (CONFIG_DISCOVERY_PATH, CONFIG_DISCOVERY_FALLBACK_PATH)
APP_CHUNK_RE = re.compile(r'src="(/_next/static/chunks/pages/_app-[0-9a-f]+\.js)"')
# pattern in the bundle: "<api-key>","endpoint":"https://...appsync-api.../graphql"
APPSYNC_PAIR_RE = re.compile(
    r'"(da2-[a-z0-9]+)","endpoint":'
    r'"(https://[a-z0-9.\-]+\.appsync-api\.[a-z0-9.\-]+/graphql)"'
)
APPSYNC_KEY_RE = re.compile(r"da2-[a-z0-9]+")
APPSYNC_ENDPOINT_RE = re.compile(
    r'"endpoint":'
    r'"(https://[a-z0-9.\-]+\.appsync-api\.[a-z0-9.\-]+/graphql)"'
)


class WAFChallenge(Exception):
    """Raised when Goodreads returns an AWS WAF JS challenge instead of content.

    The challenge comes back as HTTP 202 with a tiny HTML body that only a
    real browser can solve, so raise_for_status() won't catch it. We detect
    the body and fail loudly rather than letting downstream parsers choke on
    the challenge markup.
    """


class GraphQLBlocked(WAFChallenge):
    """Raised when AppSync answers a GraphQL query with the WAF challenge.

    Since Dec 2026 Goodreads answers every GraphQL POST from a client that is
    not a real browser with the HTTP 202 challenge (#499). The data behind it
    has no other public route for some tools, so this is the error those
    tools give. A subclass of WAFChallenge, so code that already catches the
    challenge still does.
    """


GRAPHQL_BLOCKED_MESSAGE = (
    "Goodreads now blocks this request: since Dec 2026 its GraphQL backend "
    "answers clients that are not a real web browser with a browser challenge "
    "(HTTP 202), and this read-only server does not run a browser (#499)."
)


WAF_MARKERS = ("awsWafCookieDomainList", "challenge-container", "AwsWafIntegration")


def _is_waf_challenge(resp: httpx.Response) -> bool:
    if resp.status_code != 202:
        return False
    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype:
        return False
    head = resp.text[:2048]
    return any(marker in head for marker in WAF_MARKERS)


class LoginRequired(Exception):
    """Raised when Goodreads answers with its sign-in page instead of content.

    A login-gated path comes back as a 302 to `/user/sign_in`, which the
    client follows to a 200 login form. Status alone looks like success, so
    without this check a scraper reads the form, finds nothing, and reports
    an empty result as if the data did not exist (#91). This server is
    unauthenticated by design, so there is no retry-with-credentials: the
    only fix is a different, still-public surface.
    """


SIGN_IN_PATH = "/user/sign_in"


def _is_sign_in_page(resp: httpx.Response) -> bool:
    return resp.url.path == SIGN_IN_PATH


def _retry_after(resp: httpx.Response) -> float:
    """Seconds the response's `Retry-After` asks the client to wait, or 0.0.

    Accepts both forms RFC 9110 allows: delta-seconds ("30") and an HTTP-date.
    A date in the past, a missing header and an unreadable one are all 0.0,
    which leaves the plain exponential backoff in charge.
    """
    value = resp.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return 0.0
    if when.tzinfo is None:  # "-0000" parses naive; HTTP-dates are GMT
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def is_rate_limited(exc: BaseException) -> bool:
    """True for the error `_request` raises when Goodreads asked it to slow
    down and it gave up: another request now is more load, not a retry."""
    return isinstance(exc, httpx.HTTPStatusError) and (
        exc.response.status_code in RATE_LIMIT_STATUSES
    )


def _describe_graphql_error(error: dict[str, Any]) -> str:
    """`getTopList: RESOURCE_NOT_FOUND: <message>`, skipping absent parts."""
    path = ".".join(map(str, error.get("path") or ()))
    parts = (path, error.get("errorType"), error.get("message"))
    return ": ".join(str(part) for part in parts if part)


class GraphQLError(Exception):
    """Raised when AppSync fails the query itself rather than part of it:
    the body has no `data`, or a root field failed (an error whose `path` is
    that field alone, or a null root field alongside `errors`).

    `errors` keeps the parsed errors that failed the query, so a caller can
    classify the failure; the message names each one's path, `errorType`
    and `message`.
    """

    def __init__(self, errors: list[dict[str, Any]]):
        self.errors = errors
        super().__init__(
            "; ".join(map(_describe_graphql_error, errors))
            or "GraphQL response carried no data and no errors."
        )

    @property
    def not_found(self) -> bool:
        """True when AppSync said the requested resource does not exist."""
        return any(e.get("errorType") == "RESOURCE_NOT_FOUND" for e in self.errors)


def parse_appsync_config(bundle_js: str) -> tuple[str, str]:
    """Extract the (endpoint, api_key) for the *prod* environment from the
    _app JS bundle. The bundle embeds several environments; the prod one is
    the (key, endpoint) pair followed by "shortName":"Prod" before the next
    pair. Falls back to the first pair if prod can't be identified.
    """
    pairs = list(APPSYNC_PAIR_RE.finditer(bundle_js))
    if not pairs:
        raise ValueError("No AppSync (key, endpoint) pair found in bundle.")
    for i, m in enumerate(pairs):
        nxt = pairs[i + 1].start() if i + 1 < len(pairs) else len(bundle_js)
        if '"shortName":"Prod"' in bundle_js[m.end():nxt]:
            return m.group(2), m.group(1)
    return pairs[0].group(2), pairs[0].group(1)


def parse_appsync_endpoint(bundle_js: str) -> str:
    """Extract the production AppSync endpoint from the _app JS bundle."""
    endpoints = list(APPSYNC_ENDPOINT_RE.finditer(bundle_js))
    if not endpoints:
        raise ValueError("No AppSync endpoint found in bundle.")
    for index, match in enumerate(endpoints):
        next_start = (
            endpoints[index + 1].start()
            if index + 1 < len(endpoints)
            else len(bundle_js)
        )
        if '"shortName":"Prod"' in bundle_js[match.end():next_start]:
            return match.group(1)
    if len(endpoints) == 1:
        return endpoints[0].group(1)
    raise ValueError("Could not identify the production AppSync endpoint.")


def parse_page_api_key(html: str) -> str | None:
    """Extract the anonymous AppSync key injected into page-level Next data."""
    match = NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    props = payload.get("props")
    if not isinstance(props, dict):
        return None
    page_props = props.get("pageProps")
    if not isinstance(page_props, dict):
        return None
    key = page_props.get("apiKey")
    return key if isinstance(key, str) and APPSYNC_KEY_RE.fullmatch(key) else None


def parse_rating(value: Any) -> float | None:
    """An average star rating as a float, or None when there is none.

    The autocomplete JSON and the shelf RSS feed send the rating as text
    ("4.29"); the GraphQL and Apollo surfaces send a number. Every tool
    returns the number, so results from different tools sort and compare
    together. Blank or non-numeric text is None, not an error: these
    surfaces are unofficial and may send anything.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        rating = float(value)
    except (TypeError, ValueError):
        return None
    return rating if math.isfinite(rating) else None


def parse_int(value: Any) -> int | None:
    """A whole number from feed text, or None for blank or non-numeric text.

    The shelf RSS feed sends counts and years as text. Zero stays 0; a caller
    that reads zero as "none" (a rating) uses `parse_user_rating`.
    """
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if text.isascii() and text.isdigit():
        return int(text)
    return None


def parse_user_rating(value: Any) -> int | None:
    """The reader's own 1-5 star rating, or None when unrated.

    The shelf feed sends "0" or an empty element for a book the user has not
    rated; both mean "no rating", not zero stars.
    """
    rating = parse_int(value)
    return rating or None


def parse_rfc822_date(value: str) -> str:
    """An RFC 822 feed date as YYYY-MM-DD, the form get_reviews uses.

    The calendar date is the one written in the feed, not converted to UTC.
    An empty value stays "" and text that does not parse is kept as it came:
    these surfaces are unofficial, so an odd date must not fail the shelf.
    """
    if not value:
        return value
    try:
        return email.utils.parsedate_to_datetime(value).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return value


class CallCancelled(BaseException):
    """Raised in a cancelled tool call's thread instead of sending a request.

    A BaseException, like asyncio's own CancelledError, so that a tool body's
    broad `except Exception` cannot swallow it and move on to its next
    request: `compare_books` records a failed book and carries on with the
    rest. `ToolCall.run` catches it, so it never leaves the worker thread.
    """


class ToolCall:
    """The cancel flag of one tool call.

    The event loop sets it with `cancel()` when the MCP client cancels the call
    or goes away. The worker thread runs the tool body through `run()`, and
    every `GoodreadsClient` request made inside it checks the flag: before it
    waits for an in-flight slot, while it waits, once it holds one, and during
    the backoff before a retry. A set flag raises `CallCancelled` instead of sending.
    A request already on the wire is not interrupted; it finishes or hits the
    client's 30 s timeout, and its result is dropped.
    """

    def __init__(self) -> None:
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Call `fn` in this thread with this call's requests cancellable.

        Returns None if the call was cancelled: nobody is waiting for the
        result by then.
        """
        token = _current_call.set(self)
        try:
            return fn(*args, **kwargs)
        except CallCancelled:
            return None
        finally:
            _current_call.reset(token)

    def _stop_if_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise CallCancelled

    def _take_slot(self, slots: threading.Semaphore) -> None:
        self._stop_if_cancelled()
        while not slots.acquire(timeout=_CANCEL_POLL):
            self._stop_if_cancelled()
        if self._cancelled.is_set():  # cancelled just as the slot came free
            slots.release()
            raise CallCancelled

    def _back_off(self, seconds: float) -> None:
        if self._cancelled.wait(seconds):
            raise CallCancelled


# The tool call the current thread is running, set by `ToolCall.run`. Unset
# (None) outside a tool call, e.g. when a test calls a tool body directly;
# requests are then not cancellable.
_current_call: contextvars.ContextVar[ToolCall | None] = contextvars.ContextVar(
    "goodreads_mcp_tool_call", default=None
)


def _stop_a_cancelled_hop(request: httpx.Request) -> None:
    """httpx request hook, run before every request it sends. A redirect is
    followed inside one `client.request`, so without this a call cancelled
    while the first response was on the wire would still send the next hop."""
    call = _current_call.get()
    if call is not None:
        call._stop_if_cancelled()


@dataclass
class GoodreadsClient:
    """One shared client per process. Safe to call from several threads at
    once: `httpx.Client` is thread-safe, the lazily created state (the session
    and the GraphQL config) is created under a lock so it is created once, and
    `_in_flight` caps how many requests are on the wire at a time.
    """

    max_retries: int = 3
    _client: httpx.Client | None = None
    _graphql_config: tuple[str, str] | None = None
    _client_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _config_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _in_flight: threading.Semaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(MAX_IN_FLIGHT), repr=False
    )

    @property
    def client(self) -> httpx.Client:
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    base_url=BASE,
                    headers=HEADERS,
                    follow_redirects=True,
                    timeout=30.0,
                    event_hooks={"request": [_stop_a_cancelled_hop]},
                )
            return self._client

    def _request(self, method: str, url: str, **kw) -> httpx.Response:
        """Send, with backoff on 429/503; nothing is sent for a cancelled call.

        Each backoff waits at least what the response's `Retry-After` asks for.
        One asking for more than MAX_RETRY_AFTER is raised without a retry.

        A GET that hits a read timeout is retried once, after the same backoff:
        a Goodreads page that normally answers in a second sometimes sends
        nothing for the whole timeout (#574). A second read timeout is raised,
        as is one on a POST.
        """
        call = _current_call.get()
        delay = 1.0
        timed_out = False
        for attempt in range(self.max_retries + 1):
            if call is None:
                self._in_flight.acquire()
            else:
                call._take_slot(self._in_flight)
            try:
                resp = self.client.request(method, url, **kw)
            except httpx.ReadTimeout:
                if method != "GET" or timed_out or attempt == self.max_retries:
                    raise
                timed_out = True
                resp = None
            finally:
                self._in_flight.release()
            retry_after = 0.0  # a timed-out request has no Retry-After
            if resp is not None:
                retry_after = _retry_after(resp)
                if (
                    resp.status_code not in RATE_LIMIT_STATUSES
                    or attempt == self.max_retries
                    or retry_after > MAX_RETRY_AFTER
                ):
                    resp.raise_for_status()
                    if _is_waf_challenge(resp):
                        raise WAFChallenge(
                            f"Goodreads returned a WAF JS challenge for {url!r} "
                            "(HTTP 202). This path can't be fetched without a real "
                            "browser; try an alternate endpoint (e.g. the .xml book "
                            "page or JSON autocomplete)."
                        )
                    if _is_sign_in_page(resp):
                        raise LoginRequired(
                            f"Goodreads redirected {url!r} to its sign-in page. "
                            "This path now needs a login, which this read-only "
                            "server does not do; try an alternate public endpoint."
                        )
                    return resp
            pause = max(delay, retry_after) + random.uniform(0, 0.5)
            if call is None:
                time.sleep(pause)
            else:
                call._back_off(pause)
            delay *= 2
        raise RuntimeError("unreachable")

    def get(self, url: str, **kw) -> httpx.Response:
        return self._request("GET", url, **kw)

    # ------------------------------------------------------------- graphql

    def graphql_config(
        self, force: bool = False, refused: tuple[str, str] | None = None
    ) -> tuple[str, str]:
        """Resolve (endpoint, api_key) for the AppSync GraphQL backend.

        Reads the anonymous key from page-level Next data and the production
        endpoint from the page's _app JS bundle, then caches them per process.
        The pages in CONFIG_DISCOVERY_PATHS are tried in order until one gives
        both the key and the bundle reference; a page that fails to load (WAF
        challenge, sign-in redirect, HTTP error other than rate limiting) is
        skipped. Legacy bundles that contain a paired key and endpoint remain
        supported. When both paths fail, the error names the primary path's
        failure first and the legacy fallback's second.

        Discovery runs under a lock: when several tool calls arrive together
        on a fresh process, the first one discovers and the rest wait for its
        answer instead of each fetching the page and bundle themselves.

        `refused` is a pair AppSync just turned away with 401/403. Discovery
        runs again unless the cached pair already differs from it, which
        means another call rediscovered first; calls refused together then
        share one rediscovery. `force` rediscovers unconditionally.
        """
        if (cached := self._cached_config(force, refused)) is not None:
            return cached
        with self._config_lock:
            if (cached := self._cached_config(force, refused)) is not None:
                return cached
            app_chunk: str | None = None
            page_key: str | None = None
            misses: list[str] = []
            for path in CONFIG_DISCOVERY_PATHS:
                try:
                    page = self.get(path).text
                except (WAFChallenge, LoginRequired, httpx.HTTPStatusError) as e:
                    if is_rate_limited(e):
                        raise  # another page is more load
                    if isinstance(e, httpx.HTTPStatusError):
                        misses.append(f"{path}: HTTP {e.response.status_code}")
                    else:
                        misses.append(f"{path}: {type(e).__name__}")
                    continue
                chunk = APP_CHUNK_RE.search(page)
                key = parse_page_api_key(page)
                if chunk and key:
                    app_chunk, page_key = chunk.group(1), key
                    break
                if chunk and app_chunk is None:
                    app_chunk = chunk.group(1)
                misses.append(
                    f"{path}: no AppSync key in __NEXT_DATA__"
                    if chunk
                    else f"{path}: no _app JS bundle reference"
                )
            if app_chunk is None:
                raise ValueError(
                    "Could not locate _app JS bundle for config on any "
                    f"discovery page ({'; '.join(misses)})."
                )
            bundle = self.get(app_chunk).text
            try:
                if page_key is None:
                    raise ValueError(
                        "No page-provided AppSync key on any discovery page "
                        f"({'; '.join(misses)})."
                    )
                self._graphql_config = (parse_appsync_endpoint(bundle), page_key)
            except ValueError as primary:
                try:
                    self._graphql_config = parse_appsync_config(bundle)
                except ValueError as fallback:
                    # Name the primary failure first: it is the path that is
                    # supposed to work, and the one a fix should start from.
                    raise ValueError(
                        f"GraphQL config discovery failed: {primary} "
                        f"Legacy pair fallback: {fallback}"
                    ) from fallback
            return self._graphql_config

    def _cached_config(
        self, force: bool, refused: tuple[str, str] | None
    ) -> tuple[str, str] | None:
        cached = self._graphql_config
        if cached is None or force or cached == refused:
            return None
        return cached

    def _graphql_post(
        self, endpoint: str, key: str, query: str, variables: dict[str, Any] | None
    ) -> httpx.Response:
        return self._request(
            "POST",
            endpoint,
            headers={"x-api-key": key, "content-type": "application/json"},
            json={"query": query, "variables": variables or {}},
        )

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict:
        """POST a GraphQL query to AppSync and return its `data`.

        Tolerates errors below a root field (GraphQL partial success — e.g. a
        deleted review's sub-resource resolves to null). Raises GraphQLError
        when the query itself failed: `data` is absent, or a root field
        failed. AppSync answers the latter with HTTP 200, the root field
        null and an error whose `path` is that field alone.

        If the key/endpoint has rotated (401/403), re-discovers it once and
        retries before giving up. When rediscovery finds the pair that was
        just refused, the refusal is not a rotation: the original error is
        raised without posting the same pair again.

        A WAF challenge in answer to the POST raises GraphQLBlocked (#499).
        The challenge is intermittent, so nothing is remembered between
        calls: each call tries GraphQL, and a tool that has a page fallback
        uses it only when its own call is challenged.
        """
        endpoint, key = self.graphql_config()
        try:
            try:
                resp = self._graphql_post(endpoint, key, query, variables)
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (401, 403):
                    raise
                refused = (endpoint, key)
                endpoint, key = self.graphql_config(refused=refused)
                if (endpoint, key) == refused:
                    raise
                resp = self._graphql_post(endpoint, key, query, variables)
        except WAFChallenge as e:
            raise GraphQLBlocked(GRAPHQL_BLOCKED_MESSAGE) from e
        body = resp.json()
        data = body.get("data")
        errors = body.get("errors") or []
        if data is None:
            raise GraphQLError(errors)
        failed = [e for e in errors if len(e.get("path") or ()) == 1]
        if not failed and None in data.values():
            failed = errors
        if failed:
            raise GraphQLError(failed)
        return data

    # ------------------------------------------------------------- parsers

    @staticmethod
    def parse_next_data(html: str) -> dict[str, Any]:
        m = NEXT_DATA_RE.search(html)
        if not m:
            raise ValueError("No __NEXT_DATA__ blob found on page.")
        return json.loads(m.group(1))

    # A React component a Rails page renders server-side, with its props as an
    # HTML-escaped JSON attribute.
    _REACT_PROPS_RE = re.compile(
        r'data-react-class="ReactComponents\.(\w+)"\s+data-react-props="([^"]*)"'
    )

    @staticmethod
    def parse_react_props(page: str, component: str) -> list[dict[str, Any]]:
        """The props of every `component` React component on a Rails page, in
        page order. The props are JSON the page embeds, so this reads data, not
        markup (AGENTS.md, "The data surfaces"). Props that are not a JSON
        object are skipped."""
        found = []
        for name, raw in GoodreadsClient._REACT_PROPS_RE.findall(page):
            if name != component:
                continue
            try:
                props = json.loads(html_mod.unescape(raw))
            except json.JSONDecodeError:
                continue
            if isinstance(props, dict):
                found.append(props)
        return found

    @staticmethod
    def parse_shelf_rss(xml_text: str) -> tuple[str | None, list[dict[str, Any]]]:
        """Return (served shelf, items) from a shelf RSS feed.

        The served shelf is the text after the last 'bookshelf: ' in the
        channel's own <title> ("Otis 's bookshelf: read" -> "read"), kept
        exactly, whitespace included: for a shelf name the user does not have,
        Goodreads serves the whole library titled "...bookshelf: read " with a
        trailing space. None when the title is missing or not of that shape.
        """
        root = ET.fromstring(xml_text)
        title = root.findtext("channel/title")
        served = None
        if title is not None and "bookshelf: " in title:
            served = title.rpartition("bookshelf: ")[2]
        items = []
        for item in root.iter("item"):
            def t(tag: str) -> str:
                el = item.find(tag)
                return (el.text or "").strip() if el is not None else ""

            items.append(
                {
                    "title": t("title"),
                    "author": t("author_name"),
                    "book_id": t("book_id"),
                    "isbn": t("isbn"),
                    "average_rating": parse_rating(t("average_rating")),
                    "my_rating": parse_user_rating(t("user_rating")),
                    "shelves": t("user_shelves"),
                    "date_added": parse_rfc822_date(t("user_date_added")),
                    "date_read": parse_rfc822_date(t("user_read_at")),
                    "year_published": parse_int(t("book_published")),
                    "cover": t("book_large_image_url") or t("book_image_url") or None,
                    "pages": parse_int(t("num_pages")),
                    "my_review": t("user_review") or None,
                    "link": t("link"),
                }
            )
        return served, items
