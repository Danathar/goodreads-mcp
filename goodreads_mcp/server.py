"""goodreads-mcp — a read-only MCP server for Goodreads, sans API.

Tools (all public data, no auth):

    search_books        JSON autocomplete endpoint
    get_book            __NEXT_DATA__ / Apollo state on book pages (.xml path)
    get_reviews         paginated reviews via the AppSync GraphQL backend
    similar_books       "readers also enjoyed" (GraphQL, or the similar-books page)
    author_books        an author's bibliography (GraphQL, or the author's books page)
    series_books        books in a series, with reading order (GraphQL)
    get_editions        published editions: formats/ISBNs (GraphQL, or the editions page)
    book_lists          Listopia lists a book appears on (GraphQL)
    popular_books       most popular books by release year/month (GraphQL)
    compare_books       rank several books by rating + polarization
    get_shelf           shelf RSS feed
    list_shelves        scraped from the public profile page (best effort)

NOTE: book HTML pages now sit behind an AWS WAF JS challenge (HTTP 202).
get_book routes around it via the .xml path. The client raises WAFChallenge
if it ever gets a challenge body so failures are obvious, not silent. The
review-list page (/review/list/{uid}) went login-only in Sep 2026; the
client raises LoginRequired on a sign-in redirect for the same reason.

get_reviews uses Goodreads' AppSync GraphQL endpoint; the client resolves the
public API key from page-level Next data and the endpoint from the web bundle
at runtime (see client.graphql_config).

The tool bodies are plain `def`s that block on httpx. `OffLoopFastMCP` runs
each call in a worker thread, so the event loop keeps answering pings while a
request is in flight, and `client.MAX_IN_FLIGHT` caps how many of those
requests overlap.
"""

from __future__ import annotations

import functools
import html as html_mod
import importlib.metadata
import inspect
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from urllib.parse import unquote

import anyio  # mcp's own async layer (it requires anyio>=4.5), not a new dependency
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .client import (
    BASE,
    GRAPHQL_BLOCKED_MESSAGE,
    GoodreadsClient,
    GraphQLBlocked,
    GraphQLError,
    LoginRequired,
    ToolCall,
    WAFChallenge,
    is_rate_limited,
    parse_rating,
)
from .config import load_user_id

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def _in_worker_thread(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a blocking tool body in a coroutine that runs it off the loop.

    `functools.wraps` carries the name, docstring and signature across, so
    FastMCP builds the same tool schema it would from `fn` itself. A cancelled
    request (the client sent notifications/cancelled, or went away) returns
    at once and sets the call's cancel flag (`client.ToolCall`), so the thread
    sends no further Goodreads request. A request already on the wire is not
    interrupted: it runs until Goodreads answers or the client's 30 s timeout
    fires, and its result is dropped.
    """

    @functools.wraps(fn)
    async def run_off_loop(*args: Any, **kwargs: Any) -> Any:
        call = ToolCall()
        try:
            return await anyio.to_thread.run_sync(
                functools.partial(call.run, fn, *args, **kwargs), abandon_on_cancel=True
            )
        except anyio.get_cancelled_exc_class():
            call.cancel()
            raise

    return run_off_loop


class OffLoopFastMCP(FastMCP):
    """A FastMCP whose plain `def` tools run in a worker thread.

    The MCP SDK calls a sync tool directly on the event loop, so while a tool
    waited on Goodreads (30 s timeout, plus up to 7 s of 429/503 backoff) the
    server could not answer a ping, act on a cancellation, or start another
    tool call (#92). Registering an async wrapper keeps the loop free. The
    functions themselves stay sync, so `compare_books` can call `get_book`
    and the offline tests call the bodies without an event loop. Cancelling
    a call stops its thread before its next Goodreads request (#206), so an
    abandoned call does not keep taking `client.MAX_IN_FLIGHT` slots.
    """

    def add_tool(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if not inspect.iscoroutinefunction(fn):
            fn = _in_worker_thread(fn)
        super().add_tool(fn, *args, **kwargs)


SERVER_INSTRUCTIONS = """\
This server returns public Goodreads data (books, reviews, shelves) for research.

Citations by default: every result includes source 'url' fields. When you use
this data in a response, cite it with those links rather than stating facts
unsourced:
  * Books — link the title to the book's 'url' (from get_book / search_books /
    similar_books / etc.).
  * Reviews — when you quote or paraphrase a review, link it to that review's
    'url' and attribute it to the reviewer (by name, optionally their
    'reviewer_url'). Note each review's star 'rating'.
  * Ratings/stats — when citing an average rating or the ratings_histogram,
    point to the book's 'url'.
  * Shelves — link books to their 'link' field.

Prefer markdown links. If a result's url field is null, say so rather than
inventing a link.
"""

mcp = OffLoopFastMCP("goodreads", instructions=SERVER_INSTRUCTIONS)
# FastMCP takes no version, so `initialize` would report the mcp SDK's own
# version as ours. Left None (the SDK default) when not installed as a package.
try:
    mcp._mcp_server.version = importlib.metadata.version("goodreads-mcp-ai")
except importlib.metadata.PackageNotFoundError:
    pass
gr = GoodreadsClient()
DEFAULT_USER_ID = load_user_id()


def _user_id(user_id: str | None) -> str:
    """The Goodreads user id to use: the argument, else the configured
    default. Either must be the number, optionally followed by '-' and the
    name slug, as in goodreads.com/user/show/<ID>-name (#205)."""
    uid = str(user_id or "").strip() or str(DEFAULT_USER_ID or "").strip()
    if not uid:
        raise ValueError(
            "No user_id given and GOODREADS_USER_ID is not configured. "
            "It's the number in goodreads.com/user/show/<ID>-name."
        )
    if not _USER_ID_RE.fullmatch(uid):
        raise ValueError(
            "user_id must be a Goodreads user id: the number, optionally "
            "followed by '-' and the name slug, e.g. '1' or '1-otis-chandler'. "
            "It's the number in goodreads.com/user/show/<ID>-name; pass just "
            f"that, not the URL. Got {uid!r}."
        )
    return uid


# Tags that end a line or a block. Each becomes a space so "spreading.<br/>And"
# does not run together; every other tag (<i>, <b>, <a>, ...) is dropped without
# one, so "<i>Into the Wild</i>," stays "Into the Wild," and "<i>un</i>conditionally"
# stays one word.
_BLOCK_TAG_RE = re.compile(
    r"</?(?:br|p|div|blockquote|li|ul|ol|h[1-6]|hr|tr|td|th|table)(?:[\s/][^>]*)?>",
    re.IGNORECASE,
)


def _clean_text(s: str | None) -> str:
    """Goodreads HTML as plain text, the one rule every tool uses.

    Block and line-break tags become a space; other tags are dropped without
    one. Entities are unescaped and whitespace collapsed.
    """
    s = _BLOCK_TAG_RE.sub(" ", s or "")
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", html_mod.unescape(s)).strip()


def _ms_to_iso(ms: Any) -> str | None:
    """Epoch-milliseconds -> YYYY-MM-DD (UTC), or None.

    Adds the offset to the epoch instead of calling ``fromtimestamp``: the
    Windows C runtime rejects negative timestamps, and Goodreads uses them
    for books published before 1970.
    """
    if not ms:
        return None
    try:
        epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
        return (epoch + timedelta(milliseconds=ms)).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _fetch_book_apollo(book_id: str) -> dict[str, Any]:
    """Fetch a book page and return its Apollo state.

    The plain /book/show/{id} HTML page now sits behind an AWS WAF JS
    challenge (HTTP 202). The .xml-suffixed path serves the identical
    Next.js page with __NEXT_DATA__ intact and is not challenged.
    """
    bid = _match_book_id(book_id).group(0)
    if not bid.endswith(".xml"):
        bid += ".xml"
    return _fetch_page_apollo(f"/book/show/{bid}", f"book page {bid!r}")


def _fetch_page_apollo(path: str, what: str) -> dict[str, Any]:
    """Fetch a Goodreads page and return the Apollo state in its
    __NEXT_DATA__. ``what`` names the page in the error."""
    page = gr.get(path)
    try:
        apollo = gr.parse_next_data(page.text)["props"]["pageProps"]["apolloState"]
    except (KeyError, TypeError):
        apollo = None
    # A renamed key would otherwise reach the model as a bare KeyError,
    # "Error executing tool get_book: 'apolloState'" (#229).
    if not isinstance(apollo, dict):
        raise ValueError(f"No apolloState in the __NEXT_DATA__ of {what}.")
    return apollo


def _root_field(apollo: dict[str, Any], name: str) -> Any:
    """The first ROOT_QUERY field called ``name``, whatever arguments its key
    carries (``getReviews({...})``), or None when the state has none."""
    root = apollo.get("ROOT_QUERY")
    return next(
        (
            value
            for key, value in (root.items() if isinstance(root, dict) else ())
            if key.split("(")[0] == name
        ),
        None,
    )


# How many `__ref` hops `_resolve_refs` follows from where it starts. The
# deepest shape read off a page is a chart edge: Work, its bestBook, then the
# book's author. Apollo entries point back at each other (a Book at its Work,
# the Work at its bestBook), so an unbounded walk would never end.
_MAX_REF_DEPTH = 3


def _resolve_refs(apollo: dict[str, Any], value: Any, depth: int = 0) -> Any:
    """`value` with every `{"__ref": key}` replaced by the Apollo entry it
    names, so page data has the nested shape a GraphQL answer has and the
    same summary helpers read both. A ref past `_MAX_REF_DEPTH` hops, or to
    an entry the page lacks, becomes an empty dict."""
    if isinstance(value, list):
        return [_resolve_refs(apollo, item, depth) for item in value]
    if not isinstance(value, dict):
        return value
    if "__ref" in value:
        if depth >= _MAX_REF_DEPTH:
            return {}
        return _resolve_refs(apollo, apollo.get(value["__ref"]) or {}, depth + 1)
    return {key: _resolve_refs(apollo, item, depth) for key, item in value.items()}


def _make_deref(apollo: dict[str, Any]):
    def deref(ref_obj: Any) -> dict:
        if isinstance(ref_obj, dict) and "__ref" in ref_obj:
            return apollo.get(ref_obj["__ref"], {})
        return ref_obj or {}

    return deref


def _find_book(apollo: dict[str, Any], book_id: str) -> dict[str, Any]:
    """The Book the page is for: the one its ROOT_QUERY getBookByLegacyId
    field points at. A book page also carries stub Book entries for other
    editions (legacyId and webUrl, no title), sometimes ahead of the page's
    own book, so "the first Book" is not a safe rule (#229). A page without
    that field falls back to the first Book that has a title.
    """
    ref = _root_field(apollo, "getBookByLegacyId")
    if ref:
        book = _make_deref(apollo)(ref)
        if not book.get("title"):
            raise ValueError(
                f"No Book object in Apollo state for '{book_id}': "
                f"getBookByLegacyId points at {ref!r}."
            )
        return book
    book = next(
        (v for k, v in apollo.items() if k.startswith("Book:") and v.get("title")),
        None,
    )
    if not book:
        raise ValueError(f"No Book object in Apollo state for '{book_id}'.")
    return book


# A Goodreads id is a number without a leading zero, optionally followed by
# the title (or user name) slug: '54493401', '11870085-the-fault-in-our-stars',
# or the older dot form '2767052.The_Hunger_Games'. Checking the whole string,
# not just its leading digits, keeps an ISBN, a URL or a query string from
# being read as whatever number it starts with, and from reaching the URL
# path (#205). The slug never holds / ? # & = % or whitespace.
_SLUG = r"[\w.-]+"
_BOOK_ID_RE = re.compile(rf"([1-9][0-9]*)(?:[-.]{_SLUG})?")
_USER_ID_RE = re.compile(rf"([1-9][0-9]*)(?:-{_SLUG})?")
_GRAPHQL_INT_MAX = 2**31 - 1


def _is_isbn(value: str) -> bool:
    """True for a checksum-valid ISBN-13 (978/979) or ISBN-10.

    Hyphens and spaces are ignored in an ISBN-13. An ISBN-10 counts only as
    one run of ten characters or split into its four groups: a book id with a
    short all-digit slug ('100000000-1') is ten characters too, and stays a
    book id.
    """
    s = re.sub(r"[-\s]", "", value).upper()
    if re.fullmatch(r"97[89][0-9]{10}", s):
        return sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(s)) % 10 == 0
    groups = len(re.split(r"[-\s]+", value))
    if re.fullmatch(r"[0-9]{9}[0-9X]", s) and groups in (1, 4):
        total = sum((10 - i) * (10 if c == "X" else int(c)) for i, c in enumerate(s))
        return total % 11 == 0
    return False


def _match_book_id(book_id: Any) -> re.Match[str]:
    """Validate a book_id (surrounding whitespace ignored). Group 0 is the
    id to put in a URL path, group 1 its number."""
    bid = str(book_id).strip()
    if _is_isbn(bid):
        raise ValueError(
            f"book_id {bid!r} is an ISBN, not a Goodreads book id. "
            "search_books finds a book by ISBN; pass the book_id it returns."
        )
    m = _BOOK_ID_RE.fullmatch(bid)
    # The backend takes the number as a GraphQL Int (32-bit); a longer one is
    # a typo'd ISBN or another number, never a book (#205).
    if m and int(m.group(1)) <= _GRAPHQL_INT_MAX:
        return m
    raise ValueError(
        "book_id must be a Goodreads book id: the number, optionally followed "
        "by '-' or '.' and the title slug, e.g. '54493401', "
        "'11870085-the-fault-in-our-stars' or '2767052.The_Hunger_Games'. "
        "For a goodreads.com/book/show/<ID>... URL pass just the number. "
        f"Got {bid!r}."
    )


def _legacy_id(book_id: str) -> int:
    """The numeric legacy id of a validated book_id: 54493401 for
    '54493401', '54493401-slug' or '54493401.Slug'."""
    return int(_match_book_id(book_id).group(1))


def _book_id(legacy_id: Any) -> str | None:
    """Render a GraphQL ``legacyId`` (an Int) as the string every tool's
    ``book_id`` parameter takes, so one tool's output feeds the next through
    the MCP layer without the host coercing it (#193). None stays None."""
    return None if legacy_id is None else str(legacy_id)


# --- GraphQL query documents (recovered from the web app's JS bundles) ----
_Q_BOOK_BY_LEGACY = (
    "query($id: Int!){ getBookByLegacyId(legacyId:$id)"
    "{ legacyId titleComplete title work{ id } } }"
)
_Q_REVIEWS = """
query($filters: BookReviewsFilterInput!, $pagination: PaginationInput){
  getReviews(filters: $filters, pagination: $pagination){
    totalCount
    edges{ node{
      rating text spoilerStatus likeCount commentCount createdAt
      creator{ name webUrl }
      shelving{ webUrl }
    }}
    pageInfo{ nextPageToken }
  }
}"""

# Be a polite guest: cap how many reviews one call will page through, and how
# many pages it may request. exclude_spoilers filters after the fetch, so the
# review cap alone does not bound requests; the page cap allows twice the 4
# pages an unfiltered call at _MAX_REVIEWS needs.
_MAX_REVIEWS = 100
_REVIEW_PAGE_SIZE = 30
_MAX_REVIEW_PAGES = 8

# get_reviews' sort parameter -> the review panel's ReviewsSort value. The
# site's "Popular reviews" (DEFAULT) is what the backend does when no sort is
# sent, so "relevance" sends none and the request stays as it always was.
_REVIEW_SORTS = {"relevance": None, "newest": "NEWEST", "oldest": "OLDEST"}
# The review panel's language codes: two-letter, lowercase, the same keys
# get_book's review_languages carries ('en', 'es'). Goodreads answers any
# other spelling ('ES', 'spa') with no reviews rather than an error.
_REVIEW_LANGUAGE_RE = re.compile(r"[a-z]{2}(?:-[A-Za-z]{2,4})?")

# Resolve a book to the kca ids the discovery queries need.
_Q_BOOK_IDS = (
    "query($id: Int!){ getBookByLegacyId(legacyId:$id){"
    " id legacyId titleComplete title"
    " work{ id legacyId }"
    " primaryContributorEdge{ node{ id name webUrl } }"
    " bookSeries{ series{ id title webUrl } } } }"
)
_Q_SIMILAR = """
query($id: ID!, $pagination: PaginationInput){
  getSimilarBooks(id: $id, pagination: $pagination){
    pageInfo{ hasNextPage nextPageToken }
    edges{ node{
      legacyId title webUrl imageUrl
      work{ stats{ averageRating ratingsCount } }
      primaryContributorEdge{ node{ name } }
    }}
  }
}"""
_Q_EDITIONS = """
query($id: ID!, $pagination: PaginationInput){
  getEditions(id: $id, pagination: $pagination){
    totalCount
    pageInfo{ hasNextPage nextPageToken }
    edges{ node{
      legacyId title webUrl imageUrl
      details{ format publicationTime publisher isbn13 numPages language{ name } }
    }}
  }
}"""
_Q_SERIES = """
query($input: GetWorksForSeriesInput!, $pagination: PaginationInput){
  getWorksForSeries(getWorksForSeriesInput: $input, pagination: $pagination){
    pageInfo{ hasNextPage nextPageToken }
    edges{
      seriesPlacement isPrimary
      node{ stats{ averageRating ratingsCount } bestBook{
        legacyId title webUrl imageUrl primaryContributorEdge{ node{ name } } } }
    }
  }
}"""
_Q_AUTHOR = """
query($input: GetWorksByContributorInput!, $pagination: PaginationInput){
  getWorksByContributor(getWorksByContributorInput: $input, pagination: $pagination){
    totalCount
    pageInfo{ hasNextPage nextPageToken }
    edges{ node{ stats{ averageRating ratingsCount } bestBook{
      legacyId title webUrl imageUrl primaryContributorEdge{ node{ name } } } }
    }
  }
}"""
_Q_BOOK_LISTS = """
query($id: ID!, $pagination: PaginationInput){
  getBookListsOfBook(id: $id, paginationInput: $pagination){
    pageInfo{ hasNextPage nextPageToken }
    edges{ node{ legacyId title webUrl userListVotesCount listBooksCount } }
  }
}"""
_Q_TOP_LIST = """
query($name: String!, $period: String!, $location: String!,
      $after: String, $limit: Int){
  getTopList(
    getTopListInput: { name: $name, period: $period, location: $location },
    pagination: { after: $after, limit: $limit }
  ){
    pageInfo{ hasNextPage nextPageToken }
    edges{
      ... on TopListBookEdge {
        rank count
        node{ __typename legacyId title webUrl imageUrl
          work{ stats{ averageRating ratingsCount } }
          primaryContributorEdge{ node{ name } } }
      }
      ... on TopListWorkEdge {
        rank count
        node{ __typename stats{ averageRating ratingsCount }
          details{ bestBook{ legacyId title webUrl imageUrl
            primaryContributorEdge{ node{ name } } } } }
      }
    }
  }
}"""

# Discovery connections are paginated in small requests and capped in total.
_MAX_DISCOVERY = 100
_DISCOVERY_PAGE_SIZE = 20
# A page of nulls alone does not end a walk, so the cap on results no longer
# bounds the requests; this does, at twice the pages a full walk needs.
_MAX_DISCOVERY_PAGES = 2 * -(-_MAX_DISCOVERY // _DISCOVERY_PAGE_SIZE)
# popular_books paginates; cap total, page size and pages, the last at twice
# the pages a full walk needs, as for discovery.
_MAX_POPULAR = 50
_POPULAR_PAGE_SIZE = 30
_MAX_POPULAR_PAGES = 2 * -(-_MAX_POPULAR // _POPULAR_PAGE_SIZE)
# compare_books fetches one book page per id; cap the fan-out.
_MAX_COMPARE = 10


def _validate_discovery_limit(limit: int) -> int:
    if limit < 0:
        raise ValueError("limit must be zero or greater.")
    return min(limit, _MAX_DISCOVERY)


def _walk_connection(
    fetch_page: Callable[[str | None], dict[str, Any]],
    max_pages: int,
    *,
    cursor_only: bool = False,
) -> Iterator[tuple[dict[str, Any], str | None]]:
    """Walk a cursor-paginated GraphQL connection, one page per step.

    ``fetch_page(token)`` requests one page (``token`` is None for the first)
    and returns the connection object. Yields ``(connection, next_token)``
    per page, where ``next_token`` is the cursor to the next page, or None
    when this page is the last: ``hasNextPage`` is false or there is no
    ``nextPageToken``. ``cursor_only`` trusts the cursor alone, for a
    connection whose ``hasNextPage`` is always null (``getReviews``).

    Every paginated tool walks through here, so this is the one place that
    decides when a walk stops: after ``max_pages`` requests, on the last
    page, after a page whose ``edges`` list is empty (a page of nulls alone
    does not end it), or on a cursor already followed. The caller stops
    sooner by leaving the loop once it has what it wants, and reports
    ``has_more`` when ``next_token`` is set or it left edges unread.

    A ``GraphQLBlocked`` that ``fetch_page`` raises (#499) passes through.
    The rule for it is the same in every paginated tool (#514): on the first
    page it is raised, so the tool can take its page route or report the
    block; on a later page the walk ends, the items already read stand,
    ``has_more`` is true and the result carries a ``note``.
    ``_paginated_graphql_edges`` applies it for the discovery tools.
    """
    token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(max_pages):
        connection = fetch_page(token) or {}
        info = connection.get("pageInfo") or {}
        next_token = info.get("nextPageToken") or None
        if not cursor_only and not info.get("hasNextPage"):
            next_token = None
        yield connection, next_token
        if not next_token or not connection.get("edges"):
            return
        # A server that hands back the same cursor must not loop forever.
        if next_token in seen_tokens:
            return
        seen_tokens.add(next_token)
        token = next_token


def _paginated_graphql_edges(
    query: str,
    connection_name: str,
    variables: dict[str, Any],
    limit: int,
) -> tuple[list[dict[str, Any]], bool, int | None, bool]:
    """Collect a bounded number of edges from a GraphQL connection.

    Returns ``(edges, has_more, total_count, cut_short)``; every returned edge
    has a ``node``. Null edges and edges whose node is null are skipped and
    not counted. Every supported discovery connection uses Goodreads' standard
    PaginationInput and PageInfo shapes.

    A ``GraphQLBlocked`` on the first page is raised, so the tool can read
    its page instead. On a later page it ends the walk (#514): the edges
    already read are returned with ``has_more`` true and ``cut_short`` true,
    and the tool adds ``_CUT_SHORT_NOTE`` to its result.
    """
    want = _validate_discovery_limit(limit)
    if want == 0:
        return [], False, None, False

    def fetch_page(token: str | None) -> dict[str, Any]:
        # Goodreads' cursor is a page number and the server derives the
        # offset from the limit sent with each request, so the page size
        # must stay constant across the walk. Overshoot is trimmed below.
        pagination: dict[str, Any] = {"limit": _DISCOVERY_PAGE_SIZE}
        if token:
            pagination["after"] = token
        page_variables = {**variables, "pagination": pagination}
        return gr.graphql(query, page_variables).get(connection_name) or {}

    collected: list[dict[str, Any]] = []
    total_count: int | None = None
    has_more = False
    cut_short = False
    any_page_read = False
    # Edges read so far, the skipped null ones included: they are not unread
    # results, so they must not make `totalCount` report more.
    read = 0

    try:
        for connection, next_token in _walk_connection(
            fetch_page, _MAX_DISCOVERY_PAGES
        ):
            any_page_read = True
            if total_count is None:
                total_count = connection.get("totalCount")

            raw_edges = connection.get("edges") or []
            page_edges = [e for e in raw_edges if e and e.get("node")]
            read += len(raw_edges)
            remaining = want - len(collected)
            collected.extend(page_edges[:remaining])
            has_more = bool(next_token) or len(page_edges) > remaining
            if len(collected) >= want:
                break
    except GraphQLBlocked:
        if not any_page_read:
            raise
        # Only a page that named a next one leads here, so `has_more` is
        # already true: Goodreads said more follow.
        cut_short = True

    if total_count is not None and read < total_count:
        has_more = True
    return collected, has_more, total_count, cut_short


_CUT_SHORT_NOTE = (
    "Goodreads blocked a later page of this list (#499), so it stops at the "
    "results read before the block. Goodreads has more than were returned."
)


def _book_by_legacy_id(query: str, book_id: str) -> dict[str, Any]:
    """Run a `getBookByLegacyId` query for `book_id` and return the book.

    AppSync fails the root field with RESOURCE_NOT_FOUND for an id it does
    not know; that becomes the same ValueError as a null book.
    """
    try:
        book = gr.graphql(query, {"id": _legacy_id(book_id)}).get("getBookByLegacyId")
    except GraphQLError as e:
        if not e.not_found:
            raise
        book = None
    if not book:
        raise ValueError(f"No book found for id {book_id!r}.")
    return book


def _resolve_book_ids(book_id: str) -> dict[str, Any]:
    """Resolve a book_id to its book/work/contributor identifiers, legacyId,
    title, and every series membership in one GraphQL call."""
    return _book_ids(_book_by_legacy_id(_Q_BOOK_IDS, book_id))


def _book_ids_from_page(book_id: str) -> dict[str, Any]:
    """What `_resolve_book_ids` gives, read off the `.xml` book page instead
    of GraphQL, for when Goodreads blocks GraphQL (#499)."""
    apollo = _fetch_book_apollo(book_id)
    return _book_ids(_resolve_refs(apollo, _find_book(apollo, book_id)))


def _book_ids_or_page(book_id: str) -> dict[str, Any]:
    """`_resolve_book_ids`, or `_book_ids_from_page` when Goodreads blocks the
    GraphQL lookup (#499). The page route of every GraphQL tool starts here."""
    try:
        return _resolve_book_ids(book_id)
    except GraphQLBlocked:
        return _book_ids_from_page(book_id)


def _book_ids(book: dict[str, Any]) -> dict[str, Any]:
    """The identifiers `_resolve_book_ids` returns, from a Book object."""
    contributor = (book.get("primaryContributorEdge") or {}).get("node") or {}
    series_memberships = []
    for membership in book.get("bookSeries") or []:
        if not membership:
            continue
        series = membership.get("series") or {}
        series_memberships.append(
            {
                "id": series.get("id"),
                "title": series.get("title"),
                "url": series.get("webUrl"),
            }
        )
    return {
        "legacy_id": _book_id(book.get("legacyId")),
        "title": book.get("titleComplete") or book.get("title"),
        "book_kca": book.get("id"),
        "work_kca": (book.get("work") or {}).get("id"),
        "work_legacy_id": _book_id((book.get("work") or {}).get("legacyId")),
        "contributor_kca": contributor.get("id"),
        "contributor_name": contributor.get("name"),
        "contributor_url": contributor.get("webUrl"),
        "series_memberships": series_memberships,
    }


def _book_summary(node: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Book node (similar-books shape) to a compact summary."""
    stats = (node.get("work") or {}).get("stats") or {}
    author = (node.get("primaryContributorEdge") or {}).get("node") or {}
    return {
        "book_id": _book_id(node.get("legacyId")),
        "title": node.get("title"),
        "author": author.get("name"),
        "average_rating": stats.get("averageRating"),
        "ratings_count": stats.get("ratingsCount"),
        "cover": node.get("imageUrl"),
        "url": node.get("webUrl"),
    }


def _work_summary(node: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Work node (series/contributor shape) via its bestBook."""
    best = node.get("bestBook") or {}
    stats = node.get("stats") or {}
    author = (best.get("primaryContributorEdge") or {}).get("node") or {}
    return {
        "book_id": _book_id(best.get("legacyId")),
        "title": best.get("title"),
        "author": author.get("name"),
        "average_rating": stats.get("averageRating"),
        "ratings_count": stats.get("ratingsCount"),
        "cover": best.get("imageUrl"),
        "url": best.get("webUrl"),
    }


def _node_summary(node: dict[str, Any]) -> dict[str, Any]:
    """Normalize a node that may be a Book or a Work to a compact summary.

    Work nodes expose their representative book at details.bestBook, the only
    place _Q_TOP_LIST selects it.
    """
    if node.get("__typename") == "Work":
        best = (node.get("details") or {}).get("bestBook") or {}
        stats = node.get("stats") or {}
        author = (best.get("primaryContributorEdge") or {}).get("node") or {}
        return {
            "book_id": _book_id(best.get("legacyId")),
            "title": best.get("title"),
            "author": author.get("name"),
            "average_rating": stats.get("averageRating"),
            "ratings_count": stats.get("ratingsCount"),
            "cover": best.get("imageUrl"),
            "url": best.get("webUrl"),
        }
    return _book_summary(node)


# ===================================================================== READ


@mcp.tool(annotations=_READ_ONLY)
def search_books(query: str, max_results: int = 10) -> list[dict[str, Any]]:
    """Search Goodreads for books by title/author/ISBN.

    Uses the JSON autocomplete endpoint (no auth, no HTML parsing).
    Returns book_id, title, author, rating info, and a cover URL.

    max_results: how many to return. The autocomplete endpoint itself
        answers with at most ~5 matches, so a larger value returns what
        Goodreads sent, not more.
    """
    if max_results < 0:
        raise ValueError("max_results must be zero or greater.")
    resp = gr.get("/book/auto_complete", params={"format": "json", "q": query})
    try:
        payload = resp.json()
    except ValueError as e:
        raise ValueError(
            f"Autocomplete answered with a body that is not JSON ({e}); "
            "the endpoint may have changed."
        ) from e
    if not isinstance(payload, list):
        raise ValueError(
            f"Autocomplete answered with a {type(payload).__name__}, not a list "
            "of books; the endpoint may have changed."
        )
    results = []
    for b in payload[:max_results]:
        book_url = b.get("bookUrl")
        results.append(
            {
                "book_id": b.get("bookId"),
                "title": b.get("title"),
                "author": (b.get("author") or {}).get("name"),
                "average_rating": parse_rating(b.get("avgRating")),
                "ratings_count": b.get("ratingsCount"),
                "pages": b.get("numPages"),
                "cover": b.get("imageUrl"),
                # Null is explicit: BASE alone would be a link to the home page.
                "url": BASE + book_url if book_url else None,
                "description": _clean_text(
                    (b.get("description") or {}).get("html")
                )[:400],
            }
        )
    return results


@mcp.tool(annotations=_READ_ONLY)
def get_book(book_id: str, review_language_limit: int = 5) -> dict[str, Any]:
    """Get full details for a book by its Goodreads id (numeric, or numeric-slug
    like '11870085-the-fault-in-our-stars' or '2767052.The_Hunger_Games'). An
    ISBN is not a book id: find the book with search_books first.

    Parses the page's embedded __NEXT_DATA__ JSON (Apollo state) rather than
    scraping the DOM, which survives markup changes. Includes the full
    ratings histogram, all series memberships, and review-language breakdown
    — use get_reviews for the actual review text. review_language_limit controls
    how many languages are returned (default 5, maximum 25).

    publication_date is this edition's; first_published is the work's first
    publication, so a reprint reports both. language is the edition's
    language name ('English'); original_title is the work's title in its
    first language, useful for translations. asin identifies a Kindle
    edition, which often has no isbn/isbn13. author_url links the author.
    Any of these is null when Goodreads does not carry it.

    When you cite details or ratings from this book, link to its 'url'.
    """
    if review_language_limit < 0:
        raise ValueError("review_language_limit must be zero or greater.")
    apollo = _fetch_book_apollo(book_id)
    deref = _make_deref(apollo)
    book = _find_book(apollo, book_id)

    author = deref(deref(book.get("primaryContributorEdge")).get("node"))
    details = book.get("details") or {}
    work = deref(book.get("work"))
    work_details = work.get("details") or {}
    stats = work.get("stats") or book.get("stats") or {}
    genres = [
        (deref(g.get("genre")) or g.get("genre") or {}).get("name")
        for g in (book.get("bookGenres") or [])
        if g  # a null genre edge is skipped, as a null series membership is
    ]

    # Ratings histogram: ratingsCountDist is [1-star, 2-star, ... 5-star].
    dist = stats.get("ratingsCountDist") or []
    histogram = (
        {str(stars): dist[stars - 1] for stars in range(5, 0, -1)}
        if len(dist) == 5
        else None
    )

    # Preserve the original first-series fields for compatibility, while also
    # exposing every series membership in the embedded Apollo state.
    series_memberships = []
    book_series = book.get("bookSeries") or []
    for membership in book_series:
        if not membership:
            continue
        series_node = deref(membership.get("series"))
        series_memberships.append(
            {
                "series": series_node.get("title"),
                "position": membership.get("userPosition"),
            }
        )
    series = series_memberships[0]["series"] if series_memberships else None
    series_position = series_memberships[0]["position"] if series_memberships else None

    language_limit = min(review_language_limit, 25)
    # Review-language breakdown, ordered by text-review count.
    langs = [lang for lang in (stats.get("textReviewsLanguageCounts") or []) if lang]
    review_languages = {
        lang.get("isoLanguageCode"): lang.get("count")
        for lang in sorted(langs, key=lambda x: -(x.get("count") or 0))[:language_limit]
        if lang.get("isoLanguageCode")
    } or None

    return {
        "book_id": _book_id(book.get("legacyId")),
        "title": book.get("titleComplete") or book.get("title"),
        "author": author.get("name"),
        "author_url": author.get("webUrl"),
        "cover": book.get("imageUrl"),
        "description": _clean_text(book.get("description")),
        "average_rating": stats.get("averageRating"),
        "ratings_count": stats.get("ratingsCount"),
        "ratings_histogram": histogram,
        "text_reviews_count": stats.get("textReviewsCount"),
        "review_languages": review_languages,
        "series": series,
        "series_position": series_position,
        "series_memberships": series_memberships,
        "pages": details.get("numPages"),
        "format": details.get("format"),
        "publisher": details.get("publisher"),
        "publication_time": details.get("publicationTime"),
        "publication_date": _ms_to_iso(details.get("publicationTime")),
        "first_published": _ms_to_iso(work_details.get("publicationTime")),
        "original_title": work_details.get("originalTitle"),
        "language": deref(details.get("language")).get("name"),
        "isbn13": details.get("isbn13"),
        "isbn": details.get("isbn"),
        "asin": details.get("asin"),
        "genres": [g for g in genres if g],
        "url": book.get("webUrl"),
    }


@mcp.tool(annotations=_READ_ONLY)
def get_reviews(
    book_id: str,
    limit: int = 10,
    min_rating: int | None = None,
    max_rating: int | None = None,
    exclude_spoilers: bool = False,
    sort: str = "relevance",
    language: str | None = None,
    search: str | None = None,
) -> dict[str, Any]:
    """Get reader reviews for a book — the actual review text, not just a score.

    Fetches from Goodreads' GraphQL backend with true pagination, so limit
    can exceed the ~30 shown on a page. Reviews aggregate across all
    editions of the work. Each review has the
    reviewer name, star rating (1-5), full text, like/comment counts, date, a
    spoiler flag, a 'url' permalink (use it to cite/link), and the reviewer's
    profile url.

    limit: max reviews to return (capped at 100 to stay polite).
    min_rating / max_rating: server-side star filters, each 1-5, e.g.
        min_rating=4 for positive reviews, max_rating=2 for the critical ones.
    exclude_spoilers: drop reviews flagged as spoilers. Paging is capped, so
        a book whose reviews are mostly spoilers can return fewer than limit.
    sort: "relevance" (default, Goodreads' "most relevant" order), "newest"
        or "oldest" — e.g. sort="newest" for what recent readers say.
    language: only reviews written in this language, as a two-letter code
        ('en', 'es'); the keys of get_book's review_languages.
    search: only reviews whose text matches these words, as the review
        panel's search box does.

    The filters apply server-side, so total_text_reviews counts the matching
    reviews. 'has_more' is true when Goodreads has reviews this call did not
    read.

    While Goodreads blocks its review backend (#499), a call with no filter,
    sort or search returns the first page of reviews the book page shows,
    with a 'note' saying so; a call with any of them raises GraphQLBlocked.
    """
    # Goodreads answers an impossible star filter with an empty page, which
    # would read as "this book has no reviews"; refuse it here instead.
    for name, value in (("min_rating", min_rating), ("max_rating", max_rating)):
        if value is not None and not 1 <= value <= 5:
            raise ValueError(f"{name} must be between 1 and 5.")
    if min_rating is not None and max_rating is not None and min_rating > max_rating:
        raise ValueError("min_rating must not be greater than max_rating.")
    if sort not in _REVIEW_SORTS:
        raise ValueError(
            f"sort must be one of {', '.join(map(repr, _REVIEW_SORTS))}; got {sort!r}."
        )
    if language is not None and not _REVIEW_LANGUAGE_RE.fullmatch(language):
        raise ValueError(
            "language must be a two-letter lowercase code such as 'en' or 'es' "
            f"(the keys of get_book's review_languages); got {language!r}."
        )
    if limit < 0:
        raise ValueError("limit must be zero or greater.")
    want = min(limit, _MAX_REVIEWS)

    narrowing: dict[str, Any] = {}
    if min_rating is not None:
        narrowing["ratingMin"] = min_rating
    if max_rating is not None:
        narrowing["ratingMax"] = max_rating
    if _REVIEW_SORTS[sort]:
        narrowing["sort"] = _REVIEW_SORTS[sort]
    if language is not None:
        narrowing["languageCode"] = language
    # The site sends no search for an empty box; neither does this.
    if search and search.strip():
        narrowing["searchText"] = search.strip()

    # The reviews connection the `.xml` book page embeds, set only when
    # Goodreads blocks GraphQL (#499).
    page_reviews: dict[str, Any] | None = None
    try:
        book = _book_by_legacy_id(_Q_BOOK_BY_LEGACY, book_id)
    except GraphQLBlocked:
        # The book page carries the first page of reviews in the default
        # order, unfiltered. A filter, sort or search has no such page.
        if narrowing:
            raise
        apollo = _fetch_book_apollo(book_id)
        book = _find_book(apollo, book_id)
        page_reviews = _book_page_review_connection(apollo)
        work_id = None
    else:
        work_id = (book.get("work") or {}).get("id")
        if not work_id:
            raise ValueError(f"Could not resolve work id for book {book_id!r}.")

    filters: dict[str, Any] = {
        "resourceType": "WORK",
        "resourceId": work_id,
        **narrowing,
    }

    def fetch_page(token: str | None) -> dict[str, Any]:
        nonlocal page_reviews
        if page_reviews is not None:
            return page_reviews
        pagination: dict[str, Any] = {"limit": _REVIEW_PAGE_SIZE}
        if token:
            pagination["after"] = token
        try:
            return gr.graphql(
                _Q_REVIEWS, {"filters": filters, "pagination": pagination}
            ).get("getReviews") or {}
        except GraphQLBlocked:
            # The reviews POST can be challenged after the lookup went
            # through. Only an unfiltered first page has the book page to
            # fall back on; a later page ends the walk (caught below).
            if narrowing or token is not None:
                raise
            page_reviews = _book_page_review_connection(_fetch_book_apollo(book_id))
            return page_reviews

    reviews: list[dict[str, Any]] = []
    total: int | None = None
    has_more = False
    # getReviews answers hasNextPage with null on every page and marks its
    # last page with an empty cursor, so the cursor alone says more follow.
    walk = _walk_connection(fetch_page, _MAX_REVIEW_PAGES, cursor_only=True)
    any_page_read = False
    cut_short = False

    def pages() -> Iterator[tuple[dict[str, Any], str | None]]:
        # A later page that Goodreads challenges ends the walk; the reviews
        # already read stand. A challenged first page has nothing to return.
        nonlocal cut_short
        try:
            yield from walk
        except GraphQLBlocked:
            if not any_page_read:
                raise
            cut_short = True

    for conn, next_token in pages() if want else ():
        any_page_read = True
        if total is None:
            total = conn.get("totalCount")
        # Null edges and null reviews are skipped: they are not reviews, so
        # they count neither toward limit nor as unread. Whether the page was
        # empty is judged on what Goodreads sent, nulls included.
        raw_edges = conn.get("edges") or []
        edges = [e for e in raw_edges if e and e.get("node")]
        unread = 0
        for index, edge in enumerate(edges):
            rev = edge["node"]
            spoiler = bool(rev.get("spoilerStatus"))
            if exclude_spoilers and spoiler:
                continue
            creator = rev.get("creator") or {}
            reviews.append(
                {
                    "reviewer": creator.get("name"),
                    "rating": rev.get("rating"),
                    "text": _clean_text(rev.get("text")),
                    "likes": rev.get("likeCount"),
                    "comments": rev.get("commentCount"),
                    "date": _ms_to_iso(rev.get("createdAt")),
                    "spoiler": spoiler,
                    "url": (rev.get("shelving") or {}).get("webUrl"),
                    "reviewer_url": creator.get("webUrl"),
                }
            )
            if len(reviews) >= want:
                unread = len(edges) - index - 1
                break
        # A remaining cursor means unread reviews, even on an empty page.
        has_more = bool(unread or next_token)
        # The book page has one page of reviews and no route to the next.
        if len(reviews) >= want or page_reviews is not None:
            break

    return {
        "book_id": _book_id(book.get("legacyId")),
        "title": book.get("titleComplete") or book.get("title"),
        "total_text_reviews": total,
        "returned": len(reviews),
        "has_more": has_more,
        "reviews": reviews,
        **(
            {"note": _REVIEWS_BLOCKED_NOTE}
            if page_reviews is not None or cut_short
            else {}
        ),
    }


_REVIEWS_BLOCKED_NOTE = (
    "Goodreads now blocks the review backend for this server (#499), so "
    "reviews may be limited to the first page (read from the book page when "
    "the first page itself is blocked), in Goodreads' default order. Star "
    "filters, sort, language, search and further pages may be unavailable "
    "until Goodreads lifts the block."
)


def _book_page_review_connection(apollo: dict[str, Any]) -> dict[str, Any]:
    """The reviews connection a `.xml` book page's Apollo state embeds, with
    its refs resolved, for get_reviews while Goodreads blocks GraphQL (#499).
    A page with no such field raises ValueError: "no connection" must not
    read as "this book has no reviews"."""
    conn = _root_field(apollo, "getReviews")
    if not conn:
        raise ValueError("No reviews in the Apollo state of the book page.")
    return _resolve_refs(apollo, conn)


@mcp.tool(annotations=_READ_ONLY)
def similar_books(book_id: str, limit: int = 10) -> dict[str, Any]:
    """"Readers also enjoyed" — books similar to the given one.

    Goodreads' own recommendation graph (hard to reproduce with web search).
    Each result has book_id/title/author/rating/url so you can chain into
    get_book or get_reviews. Results paginate in batches and limit is capped
    at 100.

    While Goodreads blocks its GraphQL backend (#499), the books come from
    the book's "similar books" page instead (about 20, in the page's order)
    and the result carries a 'note' saying so. When only a later page is
    blocked, the books already read are returned, with 'has_more' true and a
    'note'.
    """
    _validate_discovery_limit(limit)
    # The book page still gives the work id the similar page is keyed on.
    ids = _book_ids_or_page(book_id)
    try:
        edges, has_more, _, cut_short = _paginated_graphql_edges(
            _Q_SIMILAR, "getSimilarBooks", {"id": ids["book_kca"]}, limit
        )
    except GraphQLBlocked:
        books, has_more = _similar_page_books(ids, limit)
        note: str | None = _SIMILAR_BLOCKED_NOTE
    else:
        books = [_book_summary(e["node"]) for e in edges]
        note = _CUT_SHORT_NOTE if cut_short else None
    return {
        "book_id": ids["legacy_id"],
        "title": ids["title"],
        "returned": len(books),
        "has_more": has_more,
        "similar": books,
        **({"note": note} if note else {}),
    }


_SIMILAR_BLOCKED_NOTE = (
    "Goodreads now blocks the recommendations backend for this server "
    "(#499), so these books were read from the book's similar-books page, "
    "in its order. The page lists about 20 books, so Goodreads may know "
    "more than were returned."
)


def _similar_page_books(
    ids: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """``(books, has_more)`` for `similar_books`, read off the page
    `/book/similar/{work_id}` while Goodreads blocks GraphQL (#499, #505).

    The page is a Rails page with no `__NEXT_DATA__`; its `SimilarBooksList`
    components carry each book's props. The first holds the book the page is
    about, so any entry of the requested work is left out; the rest are the
    recommendations, the top few first. The page does not say how many the
    recommendation graph holds, so `has_more` here is true only when books
    were left unread. A book with no work id raises the block; a page with no
    list raises ValueError, which must not read as "no similar books".
    """
    work_id = ids.get("work_legacy_id")
    if not work_id:
        raise GraphQLBlocked(GRAPHQL_BLOCKED_MESSAGE)
    path = f"/book/similar/{work_id}"
    lists = gr.parse_react_props(gr.get(path).text, "SimilarBooksList")
    if not lists:
        raise ValueError(f"No similar-books list on the page {path!r}.")
    books: list[dict[str, Any]] = []
    seen: set[str] = set()
    for props in lists:
        for item in props.get("similarBooks") or []:
            book = (item or {}).get("book") or {}
            bid = _book_id(book.get("bookId"))
            if not bid or bid in seen or _book_id(book.get("workId")) == work_id:
                continue
            seen.add(bid)
            author = book.get("author") or {}
            book_url = book.get("bookUrl")
            books.append(
                {
                    "book_id": bid,
                    "title": book.get("bookTitleBare") or book.get("title"),
                    "author": author.get("name"),
                    "average_rating": parse_rating(book.get("avgRating")),
                    "ratings_count": book.get("ratingsCount"),
                    "cover": book.get("imageUrl"),
                    "url": BASE + book_url if book_url else None,
                }
            )
    want = _validate_discovery_limit(limit)
    return books[:want], len(books) > want


@mcp.tool(annotations=_READ_ONLY)
def author_books(book_id: str, limit: int = 20) -> dict[str, Any]:
    """List an author's works (bibliography), given any of their books.

    Resolves the book's primary author, then returns their works ranked by
    popularity. Each result has book_id/title/author/rating/url. Results
    paginate in batches and limit is capped at 100.

    While Goodreads blocks its GraphQL backend (#499), the works come from
    the author's books page instead (one request, in the page's popularity
    order, with small cover thumbnails) and the result carries a 'note'
    saying so. When only a later page is blocked, the works already read are
    returned, with 'has_more' true and a 'note'.
    """
    _validate_discovery_limit(limit)
    # The book page still names the author and links their page (#499).
    ids = _book_ids_or_page(book_id)
    if not ids["contributor_kca"]:
        raise ValueError(f"Could not resolve an author for book {book_id!r}.")
    try:
        edges, has_more, total_count, cut_short = _paginated_graphql_edges(
            _Q_AUTHOR,
            "getWorksByContributor",
            {
                "input": {"id": ids["contributor_kca"]},
            },
            limit,
        )
    except GraphQLBlocked:
        works, has_more, total_count = _author_page_works(ids, limit)
        note: str | None = _AUTHOR_BLOCKED_NOTE
    else:
        works = [_work_summary(e["node"]) for e in edges]
        note = _CUT_SHORT_NOTE if cut_short else None
    return {
        "author": ids["contributor_name"],
        "author_url": ids["contributor_url"],
        "total_works": total_count,
        "returned": len(works),
        "has_more": has_more,
        "works": works,
        **({"note": note} if note else {}),
    }


_AUTHOR_BLOCKED_NOTE = (
    "Goodreads now blocks the bibliography backend for this server (#499), "
    "so these works were read from the author's books page, in its order. "
    "'total_works' is the count that page states, and 'cover' is the page's "
    "small thumbnail."
)

# The author's books page `/author/list/{id}` is legacy Rails markup with no
# embedded JSON for its works (#505), so `_author_page_works` reads the markup:
# the one exception AGENTS.md allows, for this tool, `get_editions` and
# `book_lists` only. Each work is a schema.org Book table row.
_AUTHOR_ROW_RE = re.compile(
    r'<tr\b[^>]*\bitemtype="https?://schema\.org/Book"[^>]*>(.*?)</tr>', re.S
)
_AUTHOR_ROW_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass="bookTitle"[^>]*\bhref="(/book/show/(\d+)[^"]*)"[^>]*>(.*?)</a>',
    re.S,
)
# The cover link's title attribute is the bare title, the one GraphQL gives;
# the title link's text adds the series ("The Hunger Games (The Hunger Games, #1)").
_AUTHOR_ROW_BARE_TITLE_RE = re.compile(r'<a title="([^"]*)" href="/book/show/')
_AUTHOR_ROW_AUTHOR_RE = re.compile(
    r'<a\b[^>]*\bclass="authorName"[^>]*>\s*<span itemprop="name">([^<]*)</span>'
)
_AUTHOR_ROW_RATING_RE = re.compile(
    r"([0-9.]+) avg rating\s*(?:&mdash;|\u2014)\s*([0-9,]+) ratings?\b"
)
_AUTHOR_ROW_COVER_RE = re.compile(r'<img\b[^>]*\bclass="bookCover"[^>]*\bsrc="([^"]+)"')
# A later page is a live "next" link; the last page has a disabled <span>.
_AUTHOR_NEXT_PAGE_RE = re.compile(r'<a\b[^>]*\bclass="next_page"')
_AUTHOR_TOTAL_RE = re.compile(r"has ([0-9,]+) books? on Goodreads")


def _author_page_works(
    ids: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool, int | None]:
    """``(works, has_more, total_works)`` for `author_books`, read off the
    author's books page `/author/list/{author_id}` while Goodreads blocks
    GraphQL (#499, #505).

    One request asks the page for `limit` works (``per_page``), so a call
    never walks pages. `has_more` is true when the page links a next page or
    holds more works than asked for. The total is the count the page's
    description states, or None. An author with no link to their page raises
    the block; a page with no works raises ValueError, which must not read as
    an author with no books.
    """
    match = re.search(r"/author/show/(\d+)", ids.get("contributor_url") or "")
    if not match:
        raise GraphQLBlocked(GRAPHQL_BLOCKED_MESSAGE)
    want = _validate_discovery_limit(limit)
    path = f"/author/list/{match.group(1)}"
    page = gr.get(path, params={"per_page": want}).text
    rows = _AUTHOR_ROW_RE.findall(page)
    works: list[dict[str, Any]] = []
    for row in rows:
        link = _AUTHOR_ROW_LINK_RE.search(row)
        if not link:
            continue
        href, legacy_id, label = link.groups()
        bare = _AUTHOR_ROW_BARE_TITLE_RE.search(row)
        author = _AUTHOR_ROW_AUTHOR_RE.search(row)
        rating = _AUTHOR_ROW_RATING_RE.search(row)
        cover = _AUTHOR_ROW_COVER_RE.search(row)
        works.append(
            {
                "book_id": legacy_id,
                "title": (
                    html_mod.unescape(bare.group(1)) if bare else _clean_text(label)
                ),
                "author": (
                    html_mod.unescape(author.group(1)).strip() if author else None
                ),
                "average_rating": parse_rating(rating.group(1)) if rating else None,
                "ratings_count": (
                    int(rating.group(2).replace(",", "")) if rating else None
                ),
                "cover": html_mod.unescape(cover.group(1)) if cover else None,
                "url": BASE + html_mod.unescape(href),
            }
        )
    # No rows, or rows with no readable title link: the layout changed.
    if not works:
        raise ValueError(f"No works list on the author page {path!r}.")
    total = _AUTHOR_TOTAL_RE.search(page)
    has_more = len(works) > want or bool(_AUTHOR_NEXT_PAGE_RE.search(page))
    return (
        works[:want],
        has_more,
        int(total.group(1).replace(",", "")) if total else None,
    )


@mcp.tool(annotations=_READ_ONLY)
def series_books(
    book_id: str, limit: int = 20, series_index: int = 0
) -> dict[str, Any]:
    """List the books in a series (with reading-order placement), given any
    book in that series. When a book belongs to multiple series, pass the
    zero-based series_index from get_book's series_memberships order.

    Each entry has the series 'placement' (e.g. '1', '0.5' for a prequel),
    'is_primary' (a main-sequence entry vs companion), and the usual
    book_id/title/author/rating/url. Results paginate in batches and limit is
    capped at 100.

    While Goodreads blocks its GraphQL backend (#499), the books come from
    the series page instead (up to 100, in the page's order) and the result
    carries a 'note' saying so; 'is_primary' is null there, because the page
    does not say which entries are main-sequence works. When a later page is
    blocked, the books also come from the series page; if that page cannot be
    read, the books already read are returned, with 'has_more' true and a
    'note'.
    """
    _validate_discovery_limit(limit)
    if series_index < 0:
        raise ValueError("series_index must be zero or greater.")
    # The book page still says whether the book is in a series, and links
    # each series' page (#499).
    ids = _book_ids_or_page(book_id)
    memberships = ids["series_memberships"]
    if not memberships:
        return {
            "book_id": ids["legacy_id"],
            "title": ids["title"],
            "series": None,
            "note": "This book isn't part of a Goodreads series.",
            "returned": 0,
            "has_more": False,
            "books": [],
        }
    if series_index >= len(memberships):
        raise ValueError(
            f"series_index {series_index} is out of range; this book has "
            f"{len(memberships)} series membership(s)."
        )
    selected_series = memberships[series_index]
    edges: list[dict[str, Any]] = []
    cut_short = False
    page: tuple[list[dict[str, Any]], bool] | None = None
    try:
        edges, has_more, _, cut_short = _paginated_graphql_edges(
            _Q_SERIES,
            "getWorksForSeries",
            {
                "input": {"id": selected_series["id"]},
            },
            limit,
        )
    except GraphQLBlocked:
        page = _series_page_books(selected_series, limit)
    if cut_short:
        # The series page lists up to 100 works, as many as `limit` allows,
        # so it answers the whole call (#505). That is why a block on a later
        # page also reads it, where the other discovery tools keep the works
        # already read (the rule in `_paginated_graphql_edges`, #514): the
        # page gives every work the call can ask for, the cut-short walk
        # only some. If the page cannot be read, those works still stand.
        try:
            page = _series_page_books(selected_series, limit)
        except (WAFChallenge, LoginRequired, httpx.HTTPError, ValueError):
            pass
    if page is not None:
        books, has_more = page
        note: str | None = _SERIES_BLOCKED_NOTE
    else:
        note = _CUT_SHORT_NOTE if cut_short else None
        books = []
        for e in edges:
            summary = _work_summary(e["node"])
            summary["placement"] = e.get("seriesPlacement")
            summary["is_primary"] = e.get("isPrimary")
            books.append(summary)
    return {
        "book_id": ids["legacy_id"],
        "title": ids["title"],
        "series": selected_series["title"],
        "series_index": series_index,
        "returned": len(books),
        "has_more": has_more,
        "books": books,
        **({"note": note} if note else {}),
    }


_SERIES_BLOCKED_NOTE = (
    "Goodreads now blocks the series backend for this server (#499), so "
    "these books were read from the series page, in its order. 'is_primary' "
    "is null: the page does not say which entries are main-sequence works."
)


def _series_page_books(
    series: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """``(books, has_more)`` for `series_books`, read off the series page
    `/series/{id}` while Goodreads blocks GraphQL (#499, #505).

    The page is a Rails page with no `__NEXT_DATA__`; its `SeriesList`
    components carry each work's best book, and their `seriesHeaders` its
    placement ("Book 1", or null for an unnumbered work). The page lists up
    to 100 works and its `FullPagePaginationControls` the series' total, so
    `has_more` is true when works were left unread or sit on a later page.
    A series with no link to its page raises the block; a page with no
    series list raises ValueError, which must not read as an empty series.
    """
    match = re.search(r"/series/(\d+)", series.get("url") or "")
    if not match:
        raise GraphQLBlocked(GRAPHQL_BLOCKED_MESSAGE)
    path = f"/series/{match.group(1)}"
    page = gr.get(path).text
    lists = gr.parse_react_props(page, "SeriesList")
    if not lists:
        raise ValueError(f"No series list on the series page {path!r}.")
    works: list[dict[str, Any]] = []
    for props in lists:
        headers = props.get("seriesHeaders") or []
        for i, item in enumerate(props.get("series") or []):
            book = (item or {}).get("book") or {}
            if not book.get("bookId"):
                continue
            header = headers[i] if i < len(headers) else None
            placement = (
                (header.removeprefix("Book ").strip() or None)
                if isinstance(header, str)
                else None
            )
            author = book.get("author") or {}
            book_url = book.get("bookUrl")
            works.append(
                {
                    "book_id": _book_id(book.get("bookId")),
                    "title": book.get("bookTitleBare") or book.get("title"),
                    "author": author.get("name"),
                    "average_rating": parse_rating(book.get("avgRating")),
                    "ratings_count": book.get("ratingsCount"),
                    "cover": book.get("imageUrl"),
                    "url": BASE + book_url if book_url else None,
                    "placement": placement,
                    "is_primary": None,
                }
            )
    want = _validate_discovery_limit(limit)
    controls = gr.parse_react_props(page, "FullPagePaginationControls")
    total = controls[0].get("numWorks") if controls else None
    has_more = len(works) > want or (isinstance(total, int) and total > len(works))
    return works[:want], has_more


@mcp.tool(annotations=_READ_ONLY)
def get_editions(book_id: str, limit: int = 20) -> dict[str, Any]:
    """List published editions of a book (formats, ISBNs, publishers, dates).

    Useful for "which edition / format / ISBN" questions. Results paginate in
    batches and limit is capped at 100.

    While Goodreads blocks its GraphQL backend (#499), the editions come from
    the book's editions page instead (one request, in the page's order, with
    small cover thumbnails and titles as the page shows them) and the result
    carries a 'note' saying so. When only a later page is blocked, the
    editions already read are returned, with 'has_more' true and a 'note'.
    """
    _validate_discovery_limit(limit)
    # The book page still gives the work id the editions page is keyed on.
    ids = _book_ids_or_page(book_id)
    try:
        edges, has_more, total_count, cut_short = _paginated_graphql_edges(
            _Q_EDITIONS, "getEditions", {"id": ids["work_kca"]}, limit
        )
    except GraphQLBlocked:
        editions, has_more, total_count = _editions_page_editions(ids, limit)
        note: str | None = _EDITIONS_BLOCKED_NOTE
    else:
        editions = []
        for e in edges:
            node = e["node"]
            details = node.get("details") or {}
            editions.append(
                {
                    "book_id": _book_id(node.get("legacyId")),
                    "title": node.get("title"),
                    "cover": node.get("imageUrl"),
                    "format": details.get("format"),
                    "publisher": details.get("publisher"),
                    "publication_time": details.get("publicationTime"),
                    "publication_date": _ms_to_iso(details.get("publicationTime")),
                    "isbn13": details.get("isbn13"),
                    "pages": details.get("numPages"),
                    "language": (details.get("language") or {}).get("name"),
                    "url": node.get("webUrl"),
                }
            )
        note = _CUT_SHORT_NOTE if cut_short else None
    return {
        "book_id": ids["legacy_id"],
        "title": ids["title"],
        "total_editions": total_count,
        "returned": len(editions),
        "has_more": has_more,
        "editions": editions,
        **({"note": note} if note else {}),
    }


_EDITIONS_BLOCKED_NOTE = (
    "Goodreads now blocks the editions backend for this server (#499), so "
    "these editions were read from the book's editions page, in its order. "
    "'title' is the page's title, with the series; 'cover' is the page's "
    "small thumbnail; 'publication_time' is null, and 'publication_date' is "
    "null unless the page gives the full day."
)

# The editions page `/work/editions/{work_id}` is legacy Rails markup with no
# embedded JSON for its editions (#505), so `_editions_page_editions` reads the
# markup: the exception AGENTS.md allows for this tool, `author_books` and
# `book_lists` only. Each edition is an `elementList` block.
_EDITION_SPLIT_RE = re.compile(r'<div class="elementList\b[^"]*">')
_EDITION_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass="bookTitle"[^>]*\bhref="(/book/show/(\d+)[^"]*)"[^>]*>(.*?)</a>',
    re.S,
)
_EDITION_COVER_RE = re.compile(
    r'<div class="leftAlignedImage"[^>]*>\s*<a\b[^>]*>\s*<img\b[^>]*\bsrc="([^"]+)"'
)
# The rows above "more details": the title, then "Published <date> by
# <publisher>" and "[<edition>, ]<format>[, <n> pages]", either one may be
# missing.
_EDITION_ROW_RE = re.compile(r'<div class="dataRow">(.*?)</div>', re.S)
_EDITION_PUBLISHED_RE = re.compile(
    r"^(?:Published|Expected publication)\b\s*(.*?)\s*(?:\bby\s+(.+))?$"
)
_EDITION_DAY_RE = re.compile(r"^([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})$")
_EDITION_PAGES_RE = re.compile(r"^(\d+)\s+pages?$")
_EDITION_ISBN13_RE = re.compile(r"\d{13}\b")
_MONTHS = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)
_EDITIONS_TOTAL_RE = re.compile(r"Showing\s+[\d,]+\s*-\s*[\d,]+\s+of\s+([\d,]+)")
# Shared by the editions and lists page parsers. A later page is a live
# "next" link; the last page has a disabled <span>.
_RAILS_NEXT_PAGE_RE = re.compile(r'<a\b[^>]*\bclass="next_page"')


def _edition_field(item: str, label: str) -> str | None:
    """The text of the "more details" value labelled `label`, or None."""
    match = re.search(
        r'<div class="dataTitle">\s*'
        + re.escape(label)
        + r'\s*</div>\s*<div class="dataValue">(.*?)</div>',
        item,
        re.S,
    )
    return (_clean_text(match.group(1)) or None) if match else None


def _edition_day(text: str) -> str | None:
    """"October 14th 2008" -> "2008-10-14"; a year or month alone is None."""
    match = _EDITION_DAY_RE.match(text)
    if not match or match.group(1).lower() not in _MONTHS:
        return None
    month = _MONTHS.index(match.group(1).lower()) + 1
    try:
        day = datetime(int(match.group(3)), month, int(match.group(2)))
    except ValueError:
        return None
    return day.date().isoformat()


def _editions_page_editions(
    ids: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool, int | None]:
    """``(editions, has_more, total_editions)`` for `get_editions`, read off
    the editions page `/work/editions/{work_id}` while Goodreads blocks
    GraphQL (#499, #505).

    One request asks the page for `limit` editions (``per_page``), so a call
    never walks pages. `has_more` is true when the page links a next page or
    holds more editions than asked for. The total is the count the page's
    "Showing" line states, or None. A book with no work id raises the block;
    a page with no editions raises ValueError, which must not read as a book
    with no editions.
    """
    work_id = ids.get("work_legacy_id")
    if not work_id:
        raise GraphQLBlocked(GRAPHQL_BLOCKED_MESSAGE)
    want = _validate_discovery_limit(limit)
    path = f"/work/editions/{work_id}"
    page = gr.get(path, params={"per_page": want}).text
    editions: list[dict[str, Any]] = []
    for item in _EDITION_SPLIT_RE.split(page)[1:]:
        link = _EDITION_LINK_RE.search(item)
        if not link:
            continue
        href, legacy_id, label = link.groups()
        fmt: str | None = None
        publisher: str | None = None
        day: str | None = None
        pages: int | None = None
        for row in _EDITION_ROW_RE.findall(item.split('<div class="moreDetails')[0]):
            if 'class="bookTitle"' in row:
                continue
            text = _clean_text(row)
            published = _EDITION_PUBLISHED_RE.match(text)
            if published:
                day = _edition_day(published.group(1))
                publisher = published.group(2) or None
                continue
            parts = [p.strip() for p in text.split(",") if p.strip()]
            count = _EDITION_PAGES_RE.match(parts[-1]) if parts else None
            if count:
                pages = int(count.group(1))
                parts.pop()
            fmt = parts[-1] if parts else None
        isbn = _EDITION_ISBN13_RE.match(_edition_field(item, "ISBN:") or "")
        cover = _EDITION_COVER_RE.search(item)
        editions.append(
            {
                "book_id": legacy_id,
                "title": _clean_text(label),
                "cover": html_mod.unescape(cover.group(1)) if cover else None,
                "format": fmt,
                "publisher": publisher,
                "publication_time": None,
                "publication_date": day,
                "isbn13": isbn.group(0) if isbn else None,
                "pages": pages,
                "language": _edition_field(item, "Edition language:"),
                "url": BASE + html_mod.unescape(href),
            }
        )
    # No blocks, or blocks with no readable title link: the layout changed.
    if not editions:
        raise ValueError(f"No editions list on the editions page {path!r}.")
    total = _EDITIONS_TOTAL_RE.search(page)
    has_more = len(editions) > want or bool(_RAILS_NEXT_PAGE_RE.search(page))
    return (
        editions[:want],
        has_more,
        int(total.group(1).replace(",", "")) if total else None,
    )


@mcp.tool(annotations=_READ_ONLY)
def book_lists(book_id: str, limit: int = 10) -> dict[str, Any]:
    """List the Listopia lists a book appears on (e.g. "Best Dystopian
    Fiction"), ordered by popularity.

    Each list has its title, total member votes, how many books it contains,
    and a 'url'. Good for "what kind of book is this / what's it grouped with"
    and for discovery. Results paginate in batches and limit is capped at 100.

    While Goodreads blocks its GraphQL backend (#499), the lists come from
    the book's lists page instead (one request: at most the 30 lists that
    page shows, in its order) and the result carries a 'note' saying so.
    When only a later page is blocked, the lists already read are returned,
    with 'has_more' true and a 'note'.

    On the lists-page route, a page with no readable list raises an error
    rather than returning no lists: the page's empty state for a book on no
    lists is not known, so it cannot be told from a changed layout.
    """
    _validate_discovery_limit(limit)
    # The book page still gives the book id the lists page is keyed on.
    ids = _book_ids_or_page(book_id)
    try:
        edges, has_more, _, cut_short = _paginated_graphql_edges(
            _Q_BOOK_LISTS, "getBookListsOfBook", {"id": ids["book_kca"]}, limit
        )
    except GraphQLBlocked:
        lists, has_more = _lists_page_lists(ids, limit)
        note: str | None = _BOOK_LISTS_BLOCKED_NOTE
    else:
        lists = [
            {
                "list_id": (n := e["node"]).get("legacyId"),
                "title": n.get("title"),
                "votes": n.get("userListVotesCount"),
                "books_count": n.get("listBooksCount"),
                "url": n.get("webUrl"),
            }
            for e in edges
        ]
        note = _CUT_SHORT_NOTE if cut_short else None
    return {
        "book_id": ids["legacy_id"],
        "title": ids["title"],
        "returned": len(lists),
        "has_more": has_more,
        "lists": lists,
        **({"note": note} if note else {}),
    }


_BOOK_LISTS_BLOCKED_NOTE = (
    "Goodreads now blocks the lists backend for this server (#499), so these "
    "lists were read from the book's lists page, in its order: at most the "
    "30 lists that page shows. 'votes' is the number of voters the page shows."
)

# The lists page `/list/book/{book_id}` (the book id, not the work id) is
# legacy Rails markup with no embedded JSON for its lists (#505), so
# `_lists_page_lists` reads the markup: the exception AGENTS.md allows for
# this tool, `author_books` and `get_editions` only. Each list is a `cell`
# block. The page ignores `per_page` and shows 30 lists.
_LIST_SPLIT_RE = re.compile(r'<div class="cell">')
_LIST_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass="listTitle"[^>]*\bhref="(/list/show/(\d+)[^"#]*)[^"]*"[^>]*>(.*?)</a>',
    re.S,
)
_LIST_BOOKS_RE = re.compile(r"out of\s+([\d,]+)\s+books?\b")
_LIST_VOTERS_RE = re.compile(r"([\d,]+)\s+voters?\b")


def _lists_page_lists(
    ids: dict[str, Any], limit: int
) -> tuple[list[dict[str, Any]], bool]:
    """``(lists, has_more)`` for `book_lists`, read off the lists page
    `/list/book/{book_id}` while Goodreads blocks GraphQL (#499, #505).

    One request, never a walk: the page shows 30 lists whatever is asked.
    `has_more` is true when the page links a next page or holds more lists
    than asked for. A page with no lists raises ValueError: its empty state
    for a book on no lists is unverified, so an empty page is treated as a
    changed layout, not as an empty result.
    """
    want = _validate_discovery_limit(limit)
    path = f"/list/book/{ids['legacy_id']}"
    page = gr.get(path).text
    lists: list[dict[str, Any]] = []
    for cell in _LIST_SPLIT_RE.split(page)[1:]:
        link = _LIST_LINK_RE.search(cell)
        if not link:
            continue
        href, list_id, label = link.groups()
        books = _LIST_BOOKS_RE.search(cell)
        voters = _LIST_VOTERS_RE.search(cell)
        lists.append(
            {
                "list_id": int(list_id),
                "title": _clean_text(label),
                "votes": int(voters.group(1).replace(",", "")) if voters else None,
                "books_count": int(books.group(1).replace(",", "")) if books else None,
                "url": BASE + html_mod.unescape(href),
            }
        )
    # No cells, or cells with no readable list link: the layout changed.
    if not lists:
        raise ValueError(f"No lists on the lists page {path!r}.")
    has_more = len(lists) > want or bool(_RAILS_NEXT_PAGE_RE.search(page))
    return lists[:want], has_more


@mcp.tool(annotations=_READ_ONLY)
def popular_books(
    year: int,
    month: int | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Most popular books by release date — Goodreads' "Popular by date" chart.

    Ranks the books/works released in a given year (or a specific month of a
    year) by how many Goodreads members have added them. Mirrors the
    goodreads.com/book/popular_by_date/<year>[/<month>] page. A year or month
    Goodreads has no chart for raises an error rather than returning no books.

    year: 4-digit release year.
    month: optional 1-12 for a single month; omit for the whole year.
    limit: how many to return (capped at 50).

    Each entry has rank, count (members who added it), and the usual
    book_id/title/author/rating/url so you can chain into get_book/get_reviews.

    While Goodreads blocks its chart backend (#499), the entries come from the
    chart page itself (about 15) and the result carries a 'note' saying so.
    """
    if not 1000 <= year <= 9999:
        raise ValueError("year must be a 4-digit release year.")
    if month is not None and not 1 <= month <= 12:
        raise ValueError("month must be between 1 and 12.")
    if limit < 0:
        raise ValueError("limit must be zero or greater.")
    name = (
        f"books-by-release-date-{year}-{month}"
        if month is not None
        else f"works-by-release-date-{year}"
    )
    want = min(limit, _MAX_POPULAR)
    # Set once the walk had to stop short, or start from the chart page,
    # because Goodreads blocks GraphQL (#499).
    blocked = False

    def fetch_page(token: str | None) -> dict[str, Any]:
        nonlocal blocked
        try:
            return gr.graphql(
                _Q_TOP_LIST,
                {
                    "name": name,
                    "period": "A",
                    "location": "ALL",
                    "after": token,
                    "limit": _POPULAR_PAGE_SIZE,
                },
            ).get("getTopList") or {}
        except GraphQLBlocked:
            if token is not None:
                raise
            blocked = True
            return _chart_page_top_list(year, month)
        except GraphQLError as e:
            # Goodreads answers a chart it does not have (a future year, say)
            # with RESOURCE_NOT_FOUND on the first page. Later in the walk
            # the chart exists, so the same answer is a failure to surface.
            if token is not None or not e.not_found:
                raise
            period = str(year) if month is None else f"{year}-{month:02d}"
            raise ValueError(
                f"Goodreads has no popular-by-date chart for {period}."
            ) from e

    entries: list[dict[str, Any]] = []
    has_more = False
    walk = _walk_connection(fetch_page, _MAX_POPULAR_PAGES)
    try:
        for page, next_token in walk if want else ():
            edges = [e for e in (page.get("edges") or []) if e and e.get("node")]
            remaining = want - len(entries)
            for edge in edges[:remaining]:
                entry = {"rank": edge.get("rank"), "count": edge.get("count")}
                entry.update(_node_summary(edge["node"]))
                entries.append(entry)
            # Same rule as _paginated_graphql_edges: the chart continues if the
            # page says so, or if we stopped at `want` with entries left unread.
            has_more = bool(next_token) or len(edges) > remaining
            if len(entries) >= want:
                break
    except GraphQLBlocked:
        # A later page needs GraphQL. The entries already read stand, and
        # has_more is still true: the page said more follow.
        blocked = True

    return {
        "year": year,
        "month": month,
        "returned": len(entries),
        "has_more": has_more,
        "books": entries,
        **({"note": _CHART_BLOCKED_NOTE} if blocked else {}),
    }


_CHART_BLOCKED_NOTE = (
    "Goodreads now blocks the chart backend for this server (#499), so the "
    "list may be limited to the entries the chart page itself shows until "
    "Goodreads lifts the block."
)


def _chart_page_top_list(year: int, month: int | None) -> dict[str, Any]:
    """The first page of a popular-by-date chart, read off the chart page's
    embedded Apollo state, for when Goodreads blocks GraphQL (#499). The page
    is the one popular_books' docstring names; it embeds about 15 entries."""
    path = f"/book/popular_by_date/{year}" + (f"/{month}" if month else "")
    apollo = _fetch_page_apollo(path, repr(path))
    if not isinstance(apollo.get("ROOT_QUERY"), dict):
        raise ValueError(f"No apolloState in the __NEXT_DATA__ of {path!r}.")
    conn = _root_field(apollo, "getTopList")
    if not conn:
        period = str(year) if month is None else f"{year}-{month:02d}"
        raise ValueError(f"Goodreads has no popular-by-date chart for {period}.")
    return _resolve_refs(apollo, conn)


@mcp.tool(annotations=_READ_ONLY)
def compare_books(book_ids: list[str]) -> dict[str, Any]:
    """Compare several books side by side by rating and rating distribution.

    Fetches each book and returns them ranked best-to-worst by average rating,
    with the ratings_histogram plus 'pct_positive' (share of 4-5 star) and
    'pct_critical' (share of 1-2 star) so you can judge not just the average
    but how divisive each book is. Pass up to 10 distinct book ids (from
    search_books etc.); one id returns that book alone. A repeated id is
    fetched once. More than 10 is refused rather than silently trimmed, so
    split the call.

    A book that fails (a bad id, a page Goodreads does not have) comes back as
    an 'error' entry and the rest are still fetched. If Goodreads asks to slow
    down (HTTP 429 or 503), the comparison stops there: the books already
    fetched are ranked as usual, the refused book keeps its 'error', and each
    book not yet asked for gets an 'error' saying it was not fetched. Wait
    before comparing those again.
    """
    if not book_ids:
        raise ValueError("Provide at least one book_id to compare.")
    # Order-preserving dedupe before the cap, so the cap counts distinct ids
    # and a repeated id costs Goodreads one request, not one per occurrence.
    book_ids = list(dict.fromkeys(book_ids))
    if len(book_ids) > _MAX_COMPARE:
        raise ValueError(
            f"compare_books takes at most {_MAX_COMPARE} book ids; "
            f"got {len(book_ids)}. Split them across calls."
        )

    results: list[dict[str, Any]] = []
    for i, bid in enumerate(book_ids):
        try:
            b = get_book(bid)
        except Exception as e:  # noqa: BLE001 — report per-book, don't abort all
            results.append({"book_id": bid, "error": str(e)})
            if is_rate_limited(e):
                # Same rule as graphql_config: the client gave up on purpose,
                # so another book is more load, not a retry of the same one.
                results.extend(
                    {
                        "book_id": skipped,
                        "error": (
                            "Not fetched: Goodreads asked to slow down "
                            f"(HTTP {e.response.status_code}), so no more books "
                            "were requested. Try again later."
                        ),
                    }
                    for skipped in book_ids[i + 1 :]
                )
                break
            continue
        hist = b.get("ratings_histogram") or {}
        total = sum(v for v in hist.values() if isinstance(v, int))
        crit = (hist.get("1") or 0) + (hist.get("2") or 0)
        pos = (hist.get("4") or 0) + (hist.get("5") or 0)
        results.append(
            {
                "book_id": b.get("book_id"),
                "title": b.get("title"),
                "author": b.get("author"),
                "average_rating": b.get("average_rating"),
                "ratings_count": b.get("ratings_count"),
                "text_reviews_count": b.get("text_reviews_count"),
                "ratings_histogram": hist or None,
                "pct_positive": round(100 * pos / total, 1) if total else None,
                "pct_critical": round(100 * crit / total, 1) if total else None,
                "url": b.get("url"),
            }
        )

    ok = [r for r in results if "error" not in r]
    errored = [r for r in results if "error" in r]
    rated = [r for r in ok if r.get("average_rating") is not None]
    unrated = [r for r in ok if r.get("average_rating") is None]
    rated.sort(key=lambda r: r["average_rating"], reverse=True)
    return {
        "compared": len(ok),
        "ranked_by": "average_rating (desc)",
        "books": rated + unrated + errored,
    }


class ShelfFeedUnavailable(RuntimeError):
    """Raised when Goodreads answers the shelf RSS feed with HTTP 404.

    Since Oct 2026 `/review/list_rss/{uid}` is a 404 page for every user id
    (#421), and no other public, unauthenticated surface serves a shelf's
    books: the review-list page needs a login (#91), its `.xml` form answers
    401, and AppSync refuses `getUserShelves` to the anonymous key. A search
    in Dec 2026 found no other route either (#523). A named error tells the
    caller the feed is gone, rather than a bare HTTP status.
    """


@mcp.tool(annotations=_READ_ONLY)
def get_shelf(
    shelf: str = "to-read",
    user_id: str | None = None,
    page: int = 1,
) -> list[dict[str, Any]]:
    """List books on a shelf via its RSS feed (public shelves; no auth).

    Common shelves: 'read', 'currently-reading', 'to-read', plus any custom
    shelf name. Names are case-sensitive and must match a shelf the user has
    (list_shelves gives them); any other name raises ValueError. An empty
    name, or '#ALL#', lists every shelf. RSS pages hold ~100 items; pass
    page=2,3,... for more (pages start at 1). Defaults to the configured
    GOODREADS_USER_ID.
    Raises LoginRequired for a private profile, whose feed is empty.
    Raises ShelfFeedUnavailable when Goodreads answers the feed with 404,
    as it has for every user since Oct 2026 (#421). No public route to a
    user's shelf exists meanwhile (#523).

    Each item has title, author, book_id, isbn, average_rating (float),
    my_rating (int 1-5; None when unrated), shelves, date_added and date_read
    (YYYY-MM-DD; "" when absent, the raw text if it is not a date),
    year_published (int or None), cover (image URL), pages (int), my_review
    (the reader's review text, may hold <br /> line breaks) and link. cover,
    pages and my_review are None when the book has none.

    When you cite a book from a shelf, link it to its 'link' field.
    """
    if page < 1:
        raise ValueError("page must be 1 or greater.")
    uid = _user_id(user_id)
    try:
        resp = gr.get(f"/review/list_rss/{uid}", params={"shelf": shelf, "page": page})
    except httpx.HTTPStatusError as e:
        if e.response.status_code != 404:
            raise
        raise ShelfFeedUnavailable(
            "Goodreads shelf feed no longer available (404): "
            f"/review/list_rss/{uid} is not served, as for every user since "
            "Oct 2026 (#421). No public route to a user's shelf exists (#523), "
            "and this read-only server does not sign in; list_shelves still "
            "gives the shelf names."
        ) from e
    served, items = gr.parse_shelf_rss(resp.text)
    # For a name the user has no shelf by, Goodreads answers 200 with the
    # whole library (#204); only the channel title says which shelf it served.
    # An empty name and Goodreads' own '#ALL#' both ask for every shelf, which
    # the feed titles "all" (#419). Goodreads trims trailing whitespace from the
    # name but not leading, so only the right side is stripped before comparing.
    expected = shelf.rstrip()
    if expected in ("", "#ALL#"):
        expected = "all"
    if served is not None and served != expected:
        raise ValueError(
            f"User {uid} has no shelf named {shelf!r}. Shelf names are "
            "case-sensitive; call list_shelves for this user's valid names."
        )
    # A private profile's feed is empty, like an empty public shelf (#358).
    # Only then, and only on page 1 (a later empty page is just the end),
    # spend one profile fetch to tell the two apart, as list_shelves does.
    if not items and page == 1:
        if _PRIVATE_PROFILE_MARKER in gr.get(f"/user/show/{uid}").text:
            raise LoginRequired(
                f"Goodreads profile {uid!r} is private: its shelves are shown "
                "only to signed-in friends, which this read-only server does not do."
            )
    return items


# A private profile is served as a normal 200 page with this box in place of
# the bookshelves module, so it has to be told apart from "no shelf links".
_PRIVATE_PROFILE_MARKER = 'id="privateProfile"'


@mcp.tool(annotations=_READ_ONLY)
def list_shelves(user_id: str | None = None) -> list[str]:
    """List a user's shelf names (scraped from their public profile page;
    best effort). Defaults to the configured user.

    Covers the exclusive shelves (read, to-read, ...) and custom shelves;
    every name works as get_shelf's 'shelf' argument. Raises LoginRequired
    for a private profile. The profile page may cap a very long shelf list.
    """
    uid = _user_id(user_id)
    # Not /review/list/{uid}: that page redirects to sign-in since Sep 2026
    # (#91). The profile's bookshelves module links the exclusive shelves as
    # ?shelf= and custom shelves as ?tag=; both feed /review/list_rss as shelf=.
    page = gr.get(f"/user/show/{uid}").text
    if _PRIVATE_PROFILE_MARKER in page:
        raise LoginRequired(
            f"Goodreads profile {uid!r} is private: its shelves are shown only "
            "to signed-in friends, which this read-only server does not do."
        )
    # An href spells its separator "&amp;" (#359), so match that form too.
    names = re.findall(r'(?:[?&]|&amp;)(?:shelf|tag)=([A-Za-z0-9_%\-]+)', page)
    seen: dict[str, None] = {}
    for n in names:
        seen.setdefault(unquote(html_mod.unescape(n)), None)
    return list(seen)


def main() -> None:
    mcp.run()  # stdio transport


if __name__ == "__main__":
    main()
