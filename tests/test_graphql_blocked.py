"""Goodreads answers GraphQL with the WAF challenge (#499).

Since Dec 2026 every AppSync POST from a client that is not a real browser
comes back as the HTTP 202 challenge. `graphql()` raises `GraphQLBlocked`
for it, a `WAFChallenge` whose message says Goodreads now blocks the request.
Nothing is remembered between calls: the challenge is intermittent, so each
call tries GraphQL itself. The tools whose
data a page still embeds fall back to that page's `__NEXT_DATA__`:

* `get_reviews` with no filter, sort or search reads the first page of
  reviews the `.xml` book page carries;
* `popular_books` reads the entries the chart page carries;
* `series_books` reads the book page to tell a standalone book, and the
  series page `/series/{id}` for a book in a series (#505). That page is a
  Rails page with no `__NEXT_DATA__`; the works are the JSON props of its
  `SeriesList` React components (fixture saved from the live page);
* `similar_books` reads `/book/similar/{work_id}` the same way (#505): the
  JSON props of its `SimilarBooksList` React components, from a fixture saved
  from the live page.
* `author_books` reads the author's books page `/author/list/{author_id}`
  (#505). That page embeds no JSON for its works, so it is the one route here
  that reads markup, under the exception AGENTS.md makes for it (fixture
  saved from the live page).
* `get_editions` reads the editions page `/work/editions/{work_id}` (#505)
  the same way: that page embeds no JSON for its editions either, so it reads
  the markup under the same exception (fixture saved from the live page).
* `book_lists` reads the book's lists page `/list/book/{book_id}` (#505), the
  book id and not the work id, the same way: the markup, under the same
  exception (fixture saved from the live page).

Everything else that needs GraphQL raises `GraphQLBlocked`.

A challenge on a later page of a walk follows one rule (#514): the items
already read stand, `has_more` is true and the result carries a note.
`series_books` is the one exception: its series page covers the whole limit,
so it reads that page instead.

These go through the real client with a mock transport, so the challenge is
detected by the same code that detects it live.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from goodreads_mcp import client as client_mod
from goodreads_mcp import server
from goodreads_mcp.client import (
    BASE,
    GoodreadsClient,
    GraphQLBlocked,
    WAFChallenge,
)

_ENDPOINT = "https://fake.appsync-api.us-east-1.amazonaws.com/graphql"

# The Hunger Games series page, saved from Goodreads on 2026-12-06 (#505).
_SERIES_PAGE = (
    Path(__file__).parent / "fixtures" / "series-73758.html"
).read_text(encoding="utf-8")
_SERIES_URL = f"{BASE}/series/73758-the-hunger-games"

# The Hunger Games "similar books" page (work 2792775), saved from Goodreads
# on 2026-12-06 (#505).
_SIMILAR_PAGE = (
    Path(__file__).parent / "fixtures" / "similar-2792775.html"
).read_text(encoding="utf-8")

# Suzanne Collins' books page, 20 works a page, saved from Goodreads on
# 2026-12-08 (#505).
_AUTHOR_PAGE = (
    Path(__file__).parent / "fixtures" / "author-list-153394.html"
).read_text(encoding="utf-8")

# The Hunger Games editions page (work 2792775), 35 editions a page, saved
# from Goodreads on 2026-12-08 (#505).
_EDITIONS_PAGE = (
    Path(__file__).parent / "fixtures" / "editions-2792775.html"
).read_text(encoding="utf-8")

# The Hunger Games lists page (book 2767052), 30 lists a page, saved from
# Goodreads on 2026-12-09 (#505).
_LISTS_PAGE = (
    Path(__file__).parent / "fixtures" / "list-book-2767052.html"
).read_text(encoding="utf-8")


def _challenge() -> httpx.Response:
    return httpx.Response(
        202,
        headers={"content-type": "text/html; charset=utf-8"},
        text=f"<html><script>{client_mod.WAF_MARKERS[0]}</script></html>",
    )


def _next_data_page(apollo: dict[str, Any]) -> str:
    data = {"props": {"pageProps": {"apolloState": apollo}}}
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(data)}</script></html>"
    )


def _review(n: int, spoiler: bool = False) -> dict[str, dict[str, Any]]:
    return {
        f"Review:r{n}": {
            "__typename": "Review",
            "rating": 5 - n % 5,
            "text": f"<b>Review</b><br>number {n}",
            "spoilerStatus": spoiler,
            "createdAt": 1600396415413,
            "likeCount": n,
            "commentCount": 1,
            "creator": {"__ref": f"User:{n}"},
            "shelving": {"__ref": f"Shelving:{n}"},
        },
        f"User:{n}": {
            "__typename": "User",
            "name": f"Reader {n}",
            "webUrl": f"{BASE}/user/show/{n}",
        },
        f"Shelving:{n}": {
            "__typename": "Shelving",
            "webUrl": f"{BASE}/review/show/{n}",
        },
    }


def _book_page(
    *,
    reviews: int = 3,
    spoilers: tuple[int, ...] = (),
    series: bool = False,
    next_token: str | None = "next",
    reviews_key: str = "getReviews",
    complete: bool = True,
    extra_edges: tuple[Any, ...] = (),
    root: bool = True,
    series_url: str | None = _SERIES_URL,
    work_legacy_id: int | None = 11,
) -> str:
    """The `.xml` book page for book 1, embedding `reviews` reviews.

    `reviews_key` is the ROOT_QUERY key of the reviews connection: the live
    page keys it without arguments, Apollo can key it with them.
    `extra_edges` are appended to the connection's edges as they are.
    """
    apollo: dict[str, Any] = {
        "ROOT_QUERY": {
            'getBookByLegacyId({"legacyId":"1"})': {"__ref": "Book:kca://book/1"},
            reviews_key: {
                "__typename": "BookReviewsConnection",
                "totalCount": 120,
                "edges": [
                    {"node": {"__ref": f"Review:r{n}"}} for n in range(1, reviews + 1)
                ]
                + list(extra_edges),
                "pageInfo": {"nextPageToken": next_token},
            },
        },
        "Book:kca://book/1": {
            "__typename": "Book",
            "id": "kca://book/1",
            "legacyId": 1,
            "title": "A Book",
            "titleComplete": "A Book: Complete",
            "work": {"__ref": "Work:kca://work/1"},
            "primaryContributorEdge": {"node": {"__ref": "Contributor:kca://author/9"}},
            "bookSeries": (
                [{"userPosition": "1", "series": {"__ref": "Series:kca://series/5"}}]
                if series
                else []
            ),
        },
        "Work:kca://work/1": {
            "__typename": "Work",
            "id": "kca://work/1",
            "legacyId": work_legacy_id,
            "bestBook": {"__ref": "Book:kca://book/1"},
        },
        "Contributor:kca://author/9": {
            "__typename": "Contributor",
            "id": "kca://author/9",
            "name": "An Author",
            "webUrl": f"{BASE}/author/show/9",
        },
        "Series:kca://series/5": {
            "__typename": "Series",
            "id": "kca://series/5",
            "title": "Arc",
            "webUrl": series_url,
        },
    }
    for n in range(1, reviews + 1):
        apollo.update(_review(n, spoiler=n in spoilers))
    if not complete:
        del apollo["Book:kca://book/1"]["titleComplete"]
    if not root:
        del apollo["ROOT_QUERY"]
    return _next_data_page(apollo)


def _chart_page(name: str, entries: int = 2) -> str:
    """A popular-by-date chart page embedding `entries` Work entries."""
    apollo: dict[str, Any] = {
        "ROOT_QUERY": {
            f'getTopList({{"getTopListInput":{{"location":"ALL","name":"{name}",'
            '"period":"A"},"pagination":{"after":null,"limit":15}})': {
                "__typename": "TopListConnection",
                "pageInfo": {"hasNextPage": True, "nextPageToken": "7B22"},
                "edges": [
                    {
                        "__typename": "TopListWorkEdge",
                        "rank": n,
                        "count": 1000 - n,
                        "node": {"__ref": f"Work:w{n}"},
                    }
                    for n in range(1, entries + 1)
                ],
            }
        }
    }
    for n in range(1, entries + 1):
        apollo[f"Work:w{n}"] = {
            "__typename": "Work",
            "stats": {"averageRating": 4.5, "ratingsCount": 100 * n},
            "details": {"bestBook": {"__ref": f"Book:b{n}"}},
        }
        apollo[f"Book:b{n}"] = {
            "__typename": "Book",
            "legacyId": 100 + n,
            "title": f"Chart Book {n}",
            "webUrl": f"{BASE}/book/show/{100 + n}",
            "imageUrl": f"https://images.example/{n}.jpg",
            "primaryContributorEdge": {"node": {"__ref": f"Contributor:c{n}"}},
            "work": {"__ref": f"Work:w{n}"},
        }
        apollo[f"Contributor:c{n}"] = {"__typename": "Contributor", "name": f"Writer {n}"}
    return _next_data_page(apollo)


@pytest.fixture
def blocked(monkeypatch):
    """A real `server.gr` whose GraphQL POSTs are all challenged.

    `pages` maps a GET path to the HTML it answers. Returns the (method, path)
    of every request, in order.
    """
    sent: list[tuple[str, str]] = []
    pages: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path))
        if request.method == "POST":
            return _challenge()
        if request.url.path in pages:
            return httpx.Response(
                200, headers={"content-type": "text/html"}, text=pages[request.url.path]
            )
        return httpx.Response(404)

    client = GoodreadsClient()
    client._client = httpx.Client(base_url=BASE, transport=httpx.MockTransport(handler))
    client._graphql_config = (_ENDPOINT, "da2-test")
    monkeypatch.setattr(server, "gr", client)
    return client, pages, sent


def _posts(sent: list[tuple[str, str]]) -> int:
    return sum(1 for method, _ in sent if method == "POST")


# ------------------------------------------------------------- graphql()


def test_a_challenged_graphql_post_raises_graphql_blocked(blocked):
    client, _, _ = blocked
    with pytest.raises(GraphQLBlocked, match="now blocks") as excinfo:
        client.graphql("query { getBookByLegacyId(legacyId: 1) { legacyId } }")
    assert isinstance(excinfo.value, WAFChallenge)
    assert "#499" in str(excinfo.value)


def test_graphql_tries_again_on_every_call(blocked):
    """The challenge is intermittent, so a challenged call must not close the
    door on the next one."""
    client, _, sent = blocked
    for _ in range(3):
        with pytest.raises(GraphQLBlocked):
            client.graphql("query { getBookByLegacyId(legacyId: 1) { legacyId } }")
    assert _posts(sent) == 3


# ------------------------------------------------------------ get_reviews


def test_get_reviews_falls_back_to_the_book_page_reviews(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3)
    res = server.get_reviews("1", limit=10)
    assert res["book_id"] == "1"
    assert res["title"] == "A Book: Complete"
    assert res["total_text_reviews"] == 120
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert "#499" in res["note"]
    first = res["reviews"][0]
    assert first == {
        "reviewer": "Reader 1",
        "rating": 4,
        "text": "Review number 1",
        "likes": 1,
        "comments": 1,
        "date": "2020-09-18",
        "spoiler": False,
        "url": f"{BASE}/review/show/1",
        "reviewer_url": f"{BASE}/user/show/1",
    }
    assert sent == [("POST", "/graphql"), ("GET", "/book/show/1.xml")]


def test_get_reviews_fallback_stops_at_the_limit(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3)
    res = server.get_reviews("1", limit=2)
    assert [r["reviewer"] for r in res["reviews"]] == ["Reader 1", "Reader 2"]
    assert res["has_more"] is True


def test_get_reviews_fallback_drops_spoilers_when_asked(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3, spoilers=(2,))
    res = server.get_reviews("1", limit=10, exclude_spoilers=True)
    assert [r["reviewer"] for r in res["reviews"]] == ["Reader 1", "Reader 3"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_rating": 4},
        {"max_rating": 2},
        {"sort": "newest"},
        {"language": "es"},
        {"search": "astrophage"},
    ],
)
def test_get_reviews_with_a_filter_raises_the_block(blocked, kwargs):
    """The book page has only the default first page: a filtered answer
    from it would be wrong, so the block is the answer."""
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3)
    with pytest.raises(GraphQLBlocked, match="#499"):
        server.get_reviews("1", limit=5, **kwargs)
    assert all(method == "POST" for method, _ in sent)


def test_get_reviews_fallback_keeps_spoilers_by_default_and_flags_them(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3, spoilers=(2,))
    res = server.get_reviews("1", limit=10)
    assert [r["spoiler"] for r in res["reviews"]] == [False, True, False]


def test_get_reviews_fallback_reads_a_connection_keyed_with_arguments(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(
        reviews=2, reviews_key='getReviews({"filters":{"resourceType":"WORK"}})'
    )
    assert server.get_reviews("1", limit=10)["returned"] == 2


def test_get_reviews_fallback_falls_back_to_the_plain_title(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(complete=False)
    assert server.get_reviews("1")["title"] == "A Book"


@pytest.mark.parametrize(
    ("limit", "has_more"),
    [
        pytest.param(2, True, id="stopped-with-reviews-left"),
        pytest.param(3, False, id="stopped-on-the-last-review"),
        pytest.param(10, False, id="read-them-all"),
    ],
)
def test_get_reviews_fallback_has_more_without_a_next_page(blocked, limit, has_more):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3, next_token=None)
    res = server.get_reviews("1", limit=limit)
    assert res["returned"] == min(limit, 3)
    assert res["has_more"] is has_more


def test_get_reviews_fallback_returns_nothing_for_a_zero_limit(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3)
    res = server.get_reviews("1", limit=0)
    assert res["returned"] == 0
    assert res["reviews"] == []


def test_get_reviews_fallback_skips_null_edges_and_reads_a_bare_review(blocked):
    """A null edge or node is not a review; a review with no creator or
    shelving still is, with null names and links."""
    _, pages, _ = blocked
    bare = {"node": {"rating": 3, "text": "Plain"}}
    pages["/book/show/1.xml"] = _book_page(
        reviews=1, extra_edges=(None, {"node": None}, bare)
    )
    res = server.get_reviews("1", limit=10)
    assert res["returned"] == 2
    assert res["reviews"][1]["reviewer"] is None
    assert res["reviews"][1]["url"] is None
    assert res["reviews"][1]["text"] == "Plain"


def test_get_reviews_fallback_on_a_page_without_reviews_raises(blocked):
    """No reviews connection on the page is not "this book has no reviews"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(root=False)
    with pytest.raises(ValueError, match="No reviews in the Apollo state"):
        server.get_reviews("1", limit=10)


# ---------------------------------------------------------- _resolve_refs


def test_resolve_refs_follows_three_hops_and_no_more():
    """Apollo entries point back at each other; the walk must end."""
    apollo = {"A": {"n": 1, "next": {"__ref": "A"}}}
    assert server._resolve_refs(apollo, {"__ref": "A"}) == {
        "n": 1,
        "next": {"n": 1, "next": {"n": 1, "next": {}}},
    }


def test_resolve_refs_reads_a_missing_entry_as_empty():
    assert server._resolve_refs({}, [{"__ref": "gone"}, 5]) == [{}, 5]


# ----------------------------------------------------------- series_books


def test_series_books_tells_a_standalone_book_from_the_book_page(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    res = server.series_books("1")
    assert res["series"] is None
    assert res["books"] == []
    assert res["title"] == "A Book: Complete"


def test_series_books_falls_back_to_the_series_page(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = _SERIES_PAGE
    res = server.series_books("1", limit=100)
    assert res["book_id"] == "1"
    assert res["title"] == "A Book: Complete"
    assert res["series"] == "Arc"
    assert res["series_index"] == 0
    assert res["returned"] == 8
    assert res["has_more"] is False
    assert "#499" in res["note"]
    assert res["books"][2] == {
        "book_id": "2767052",
        "title": "The Hunger Games",
        "author": "Suzanne Collins",
        "average_rating": 4.36,
        "ratings_count": 10410581,
        "cover": "https://i.gr-assets.com/images/S/compressed.photo.goodreads.com"
        "/books/1586722975i/2767052._SX120_.jpg",
        "url": f"{BASE}/book/show/2767052-the-hunger-games",
        "placement": "1",
        "is_primary": None,
    }
    # Both SeriesList components, in page order; unnumbered works have no
    # placement.
    assert [b["placement"] for b in res["books"]] == [
        "0", "0.5", "1", "2", "3", "1-3", None, None,
    ]
    assert all(b["book_id"] and b["url"] for b in res["books"])
    # The book lookup is challenged, the book page shows a series, the series
    # query is tried (and challenged) on its own, then the series page.
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/show/1.xml"),
        ("POST", "/graphql"),
        ("GET", "/series/73758"),
    ]


@pytest.mark.parametrize(
    ("limit", "has_more"),
    [
        pytest.param(3, True, id="stopped-with-works-left"),
        pytest.param(8, False, id="stopped-on-the-last-work"),
    ],
)
def test_series_books_fallback_stops_at_the_limit(blocked, limit, has_more):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = _SERIES_PAGE
    res = server.series_books("1", limit=limit)
    assert res["returned"] == limit
    assert [b["book_id"] for b in res["books"]][:2] == ["51901147", "214331246"]
    assert res["has_more"] is has_more


def test_series_books_fallback_has_more_when_the_series_runs_past_the_page(blocked):
    """The page lists 100 works and says how many the series has; works on a
    later page are unread."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = _SERIES_PAGE.replace("numWorks&quot;:8", "numWorks&quot;:150")
    res = server.series_books("1", limit=100)
    assert res["returned"] == 8
    assert res["has_more"] is True


def test_series_books_falls_back_when_only_the_series_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered (with the series' link); the series POST was
    challenged."""
    _, pages, sent = blocked
    pages["/series/73758"] = _SERIES_PAGE
    lookup = {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "bookSeries": [
                {"series": {"id": "kca://series/5", "title": "Arc", "webUrl": _SERIES_URL}}
            ],
        }
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return lookup
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.series_books("1", limit=5)
    assert res["series"] == "Arc"
    assert res["returned"] == 5
    assert res["has_more"] is True
    assert "#499" in res["note"]
    assert sent == [("GET", "/series/73758")]


def test_the_book_ids_query_asks_for_the_series_link():
    """The fallback needs the series' page; a lookup that answered must
    carry it too."""
    assert "series{ id title webUrl }" in server._Q_BOOK_IDS


def test_series_books_without_a_series_link_raises_the_block(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(series=True, series_url=None)
    with pytest.raises(GraphQLBlocked, match="now blocks"):
        server.series_books("1")
    assert ("GET", "/series/73758") not in sent


def test_series_books_on_a_series_page_without_a_list_raises(blocked):
    """No series list on the page is not "this series has no books"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = "<html><body>Nothing here</body></html>"
    with pytest.raises(ValueError, match="No series list on the series page '/series/73758'"):
        server.series_books("1")


def _react(component: str, props: Any) -> str:
    return (
        f'<div data-react-class="ReactComponents.{component}" '
        f'data-react-props="{html.escape(json.dumps(props))}"></div>'
    )


def test_series_books_fallback_skips_empty_items_and_reads_a_bare_book(blocked):
    """A null item or one with no book id is not a work; a work with fewer
    headers than items, no author, rating or link still is, with nulls."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = _react(
        "SeriesList",
        {
            "series": [
                None,
                {"book": {"title": "No id"}},
                {"book": {"bookId": "7", "title": "Seven (Arc, #2)", "avgRating": "4.10"}},
                {"book": {"bookId": "8", "bookTitleBare": "Eight"}},
            ],
            "seriesHeaders": [None, None, "Book 2", "Book "],
        },
    ) + _react("SeriesList", {"series": [{"book": {"bookId": 9}}], "seriesHeaders": None})
    res = server.series_books("1", limit=10)
    assert res["books"][0] == {
        "book_id": "7",
        "title": "Seven (Arc, #2)",
        "author": None,
        "average_rating": 4.1,
        "ratings_count": None,
        "cover": None,
        "url": None,
        "placement": "2",
        "is_primary": None,
    }
    assert [b["title"] for b in res["books"]] == ["Seven (Arc, #2)", "Eight", None]
    assert [b["placement"] for b in res["books"]] == ["2", None, None]
    assert res["books"][2]["book_id"] == "9"
    # No pagination controls: nothing says more works exist.
    assert res["has_more"] is False


def test_react_props_reads_only_the_named_component_s_json_objects():
    page = (
        _react("SeriesList", {"n": 1})
        + _react("SeriesHeader", {"n": 2})
        + _react("SeriesList", [1, 2])
        + '<div data-react-class="ReactComponents.SeriesList" data-react-props="{oops"></div>'
        + _react("SeriesList", {"n": 3})
    )
    assert GoodreadsClient.parse_react_props(page, "SeriesList") == [{"n": 1}, {"n": 3}]


def test_react_props_skips_unreadable_json_after_a_readable_object():
    """Props that do not parse are skipped, not read again as the props before."""
    page = (
        _react("SeriesList", {"n": 1})
        + '<div data-react-class="ReactComponents.SeriesList" data-react-props="{oops"></div>'
    )
    assert GoodreadsClient.parse_react_props(page, "SeriesList") == [{"n": 1}]


def test_series_books_fallback_skips_a_list_with_no_series(blocked):
    """A SeriesList whose `series` is null or missing holds no works; the
    lists after it are still read."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = (
        _react("SeriesList", {"series": None, "seriesHeaders": None})
        + _react("SeriesList", {"seriesHeaders": None})
        + _react("SeriesList", {"series": [{"book": {"bookId": 9}}], "seriesHeaders": None})
    )
    res = server.series_books("1", limit=10)
    assert [b["book_id"] for b in res["books"]] == ["9"]


def test_series_books_fallback_reads_the_first_pagination_controls(blocked):
    """The total comes from the first FullPagePaginationControls."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(series=True)
    pages["/series/73758"] = (
        _react("SeriesList", {"series": [{"book": {"bookId": 9}}], "seriesHeaders": None})
        + _react("FullPagePaginationControls", {"numWorks": 150})
        + _react("FullPagePaginationControls", {"numWorks": 1})
    )
    res = server.series_books("1", limit=10)
    assert res["has_more"] is True


def test_series_books_carries_no_note_when_graphql_answers(monkeypatch):
    lookup = {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "bookSeries": [{"series": {"id": "kca://series/5", "title": "Arc"}}],
        }
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return lookup
        return {"getWorksForSeries": {"edges": [], "pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.series_books("1", limit=5)
    assert res["series"] == "Arc"
    assert "note" not in res


# ------------------------------------------------------------- book_lists


def test_book_lists_falls_back_to_the_lists_page(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = _LISTS_PAGE
    res = server.book_lists("1", limit=100)
    assert res["book_id"] == "1"
    assert res["title"] == "A Book: Complete"
    assert res["returned"] == 30
    # The page links a next page, so more lists follow.
    assert res["has_more"] is True
    assert res["note"] == server._BOOK_LISTS_BLOCKED_NOTE
    assert "#499" in res["note"]
    assert res["lists"][0] == {
        "list_id": 1,
        "title": "Best Books Ever",
        "votes": 300030,
        "books_count": 80459,
        "url": f"{BASE}/list/show/1.Best_Books_Ever",
    }
    by_id = {lst["list_id"]: lst for lst in res["lists"]}
    # Entities are decoded.
    assert by_id[3]["title"] == "Best Science Fiction & Fantasy Books"
    assert res["lists"][-1] == {
        "list_id": 4960,
        "title": "Best Dystopian Books for Teens",
        "votes": 2167,
        "books_count": 560,
        "url": f"{BASE}/list/show/4960.Best_Dystopian_Books_for_Teens",
    }
    assert all(
        lst["title"] and lst["votes"] and lst["books_count"] for lst in res["lists"]
    )
    # The lookup is challenged, the book page gives the book, the lists
    # query is tried (and challenged) on its own, then the lists page, keyed
    # on the book id.
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/show/1.xml"),
        ("POST", "/graphql"),
        ("GET", "/list/book/1"),
    ]


@pytest.mark.parametrize(
    ("limit", "next_page", "returned", "has_more"),
    [
        pytest.param(5, True, 5, True, id="stopped-with-a-next-page"),
        pytest.param(5, False, 5, True, id="stopped-with-lists-left-on-the-page"),
        pytest.param(30, False, 30, False, id="stopped-on-the-last-list"),
        pytest.param(100, False, 30, False, id="fewer-than-asked-for"),
    ],
)
def test_book_lists_fallback_has_more_only_when_lists_are_left(
    blocked, limit, next_page, returned, has_more
):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = _LISTS_PAGE if next_page else _no_next_page(_LISTS_PAGE)
    res = server.book_lists("1", limit=limit)
    assert res["returned"] == returned
    assert len(res["lists"]) == returned
    assert res["lists"][0]["list_id"] == 1
    assert res["has_more"] is has_more
    # One request, never a walk.
    assert [s for s in sent if s[1].startswith("/list/")] == [("GET", "/list/book/1")]


def test_book_lists_falls_back_when_only_the_lists_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered; the lists POST was challenged."""
    _, pages, sent = blocked
    pages["/list/book/1"] = _LISTS_PAGE

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.book_lists("1", limit=3)
    assert res["title"] == "A Book"
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert res["note"] == server._BOOK_LISTS_BLOCKED_NOTE
    assert sent == [("GET", "/list/book/1")]


def test_book_lists_on_a_page_without_lists_raises(blocked):
    """No lists on the page is not "this book is on no lists"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = "<html><body>Nothing here</body></html>"
    with pytest.raises(ValueError, match="No lists on the lists page '/list/book/1'"):
        server.book_lists("1")


def test_book_lists_on_a_page_with_unreadable_cells_raises(blocked):
    """Cells whose list link no longer matches are not "no lists" either."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = _LISTS_PAGE.replace(
        'class="listTitle"', 'class="listTitle extra"'
    )
    with pytest.raises(ValueError, match="No lists on the lists page"):
        server.book_lists("1")


def test_book_lists_fallback_reads_bare_cells_with_nulls(blocked):
    """A cell with no list link is not a list; a list with no book or voter
    count still is one, with nulls. One voter and one book read as such."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = (
        "<html><body>"
        '<div class="cell"><div class="listImgs"></div>No link</div>'
        '<div class="cell"><a class="listTitle" href="/list/show/7">Seven &amp; Co</a>'
        '<br /><div class="listFullDetails"></div></div>'
        '<div class="cell"><a class="listTitle" href="/list/show/8.Eight#1">Eight</a>'
        '<br /><div class="listFullDetails">1st out of 1 book &mdash; 1 voter</div></div>'
        "</body></html>"
    )
    res = server.book_lists("1", limit=10)
    assert res["lists"] == [
        {
            "list_id": 7,
            "title": "Seven & Co",
            "votes": None,
            "books_count": None,
            "url": f"{BASE}/list/show/7",
        },
        {
            "list_id": 8,
            "title": "Eight",
            "votes": 1,
            "books_count": 1,
            "url": f"{BASE}/list/show/8.Eight",
        },
    ]
    assert res["has_more"] is False


def test_book_lists_fallback_ignores_a_list_link_above_the_first_cell(blocked):
    """Markup before the first list cell is page chrome, never a list, even
    when it holds a link shaped like one."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/list/book/1"] = (
        "<html><body>"
        '<h1><a class="listTitle" href="/list/show/99.Header">Header</a></h1>'
        '<div class="cell"><a class="listTitle" href="/list/show/7">Seven</a></div>'
        "</body></html>"
    )
    res = server.book_lists("1", limit=10)
    assert [lst["list_id"] for lst in res["lists"]] == [7]

def test_book_lists_keeps_graphql_when_it_answers(monkeypatch):
    """No challenge: the GraphQL result is returned as before, with no note
    and no page read."""

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        return {
            "getBookListsOfBook": {
                "pageInfo": {"hasNextPage": False, "nextPageToken": None},
                "edges": [{"node": {"legacyId": 7, "title": "Seven"}}],
            }
        }

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the page must not be read when GraphQL answers")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = server.book_lists("1", limit=5)
    assert "note" not in res
    assert res["returned"] == 1
    assert res["has_more"] is False
    assert res["lists"][0]["list_id"] == 7


# ---------------------------------------------------------- similar_books


def test_similar_books_falls_back_to_the_similar_page(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=2792775)
    pages["/book/similar/2792775"] = _SIMILAR_PAGE
    res = server.similar_books("1", limit=100)
    assert res["book_id"] == "1"
    assert res["title"] == "A Book: Complete"
    assert res["returned"] == 20
    assert res["has_more"] is False
    assert "#499" in res["note"]
    # The two "Readers also enjoyed" books first, then the rest, in page order.
    assert res["similar"][0] == {
        "book_id": "42844155",
        "title": "Harry Potter and the Philosopher's Stone",
        "author": "J.K. Rowling",
        "average_rating": 4.44,
        "ratings_count": 2321830,
        "cover": "https://i.gr-assets.com/images/S/compressed.photo.goodreads.com"
        "/books/1598823299i/42844155._SX120_.jpg",
        "url": f"{BASE}/book/show/42844155-harry-potter-and-the-philosopher-s-stone",
    }
    assert [b["book_id"] for b in res["similar"]][1:3] == ["41865", "13335037"]
    assert res["similar"][-1]["title"] == "City of Bones"
    assert all(b["book_id"] and b["title"] and b["url"] for b in res["similar"])
    # The page's first list is the book it is about; it is not a recommendation.
    assert "2767052" not in [b["book_id"] for b in res["similar"]]
    # The book lookup is challenged, the book page gives the work, the
    # similar-books query is tried (and challenged) on its own, then the page.
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/show/1.xml"),
        ("POST", "/graphql"),
        ("GET", "/book/similar/2792775"),
    ]


@pytest.mark.parametrize(
    ("limit", "has_more"),
    [
        pytest.param(5, True, id="stopped-with-books-left"),
        pytest.param(20, False, id="stopped-on-the-last-book"),
    ],
)
def test_similar_books_fallback_stops_at_the_limit(blocked, limit, has_more):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=2792775)
    pages["/book/similar/2792775"] = _SIMILAR_PAGE
    res = server.similar_books("1", limit=limit)
    assert res["returned"] == limit
    assert [b["book_id"] for b in res["similar"]][:2] == ["42844155", "41865"]
    assert res["has_more"] is has_more


def test_similar_books_falls_back_when_only_the_similar_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered (with the work's legacy id); the similar-books
    POST was challenged."""
    _, pages, sent = blocked
    pages["/book/similar/2792775"] = _SIMILAR_PAGE
    lookup = {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "work": {"id": "kca://work/1", "legacyId": 2792775},
        }
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return lookup
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.similar_books("1", limit=3)
    assert res["title"] == "A Book"
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert "#499" in res["note"]
    assert sent == [("GET", "/book/similar/2792775")]


def test_the_book_ids_query_asks_for_the_work_legacy_id():
    """The similar page is keyed on the work's legacy id; a lookup that
    answered must carry it too."""
    assert "work{ id legacyId }" in server._Q_BOOK_IDS


def test_similar_books_without_a_work_id_raises_the_block(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=None)
    with pytest.raises(GraphQLBlocked, match="now blocks"):
        server.similar_books("1")
    assert not [s for s in sent if s[1].startswith("/book/similar/")]


def test_similar_books_on_a_page_without_a_list_raises(blocked):
    """No list on the page is not "this book has no similar books"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/book/similar/11"] = "<html><body>Nothing here</body></html>"
    with pytest.raises(ValueError, match="No similar-books list on the page '/book/similar/11'"):
        server.similar_books("1")


def test_similar_books_fallback_skips_the_source_book_repeats_and_bare_entries(blocked):
    """An entry of the requested work is the book the page is about; a repeat
    or an entry with no book id is not another recommendation; a book with no
    author, rating or link still is one, with nulls."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/book/similar/11"] = _react(
        "SimilarBooksList",
        {"similarBooks": [{"book": {"bookId": "1", "workId": "11", "title": "Self"}}]},
    ) + _react("SimilarBooksList", {}) + _react(
        "SimilarBooksList", {"similarBooks": None}
    ) + _react(
        "SimilarBooksList",
        {
            "similarBooks": [
                None,
                {"book": {"title": "No id"}},
                {"book": {"bookId": "7", "workId": "70", "title": "Seven (Arc, #2)",
                          "avgRating": "4.10", "bookUrl": "/book/show/7"}},
                {"book": {"bookId": "7", "workId": "70", "title": "Seven again"}},
                {"book": {"bookId": 8, "bookTitleBare": "Eight"}},
            ]
        },
    )
    res = server.similar_books("1", limit=10)
    assert res["similar"] == [
        {
            "book_id": "7",
            "title": "Seven (Arc, #2)",
            "author": None,
            "average_rating": 4.1,
            "ratings_count": None,
            "cover": None,
            "url": f"{BASE}/book/show/7",
        },
        {
            "book_id": "8",
            "title": "Eight",
            "author": None,
            "average_rating": None,
            "ratings_count": None,
            "cover": None,
            "url": None,
        },
    ]
    assert res["returned"] == 2
    assert res["has_more"] is False


def test_similar_books_keeps_graphql_when_it_answers(monkeypatch):
    """No challenge: the GraphQL result is returned as before, with no note
    and no page read."""
    node = {
        "legacyId": 7,
        "title": "Seven",
        "webUrl": f"{BASE}/book/show/7",
        "imageUrl": "https://images.example/7.jpg",
        "work": {"stats": {"averageRating": 4.2, "ratingsCount": 90}},
        "primaryContributorEdge": {"node": {"name": "Writer"}},
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return {
                "getBookByLegacyId": {
                    "legacyId": 1,
                    "id": "kca://book/1",
                    "title": "A Book",
                    "work": {"id": "kca://work/1", "legacyId": 11},
                }
            }
        return {
            "getSimilarBooks": {
                "pageInfo": {"hasNextPage": False, "nextPageToken": None},
                "edges": [{"node": node}],
            }
        }

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the page must not be read when GraphQL answers")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = server.similar_books("1", limit=5)
    assert "note" not in res
    assert res["returned"] == 1
    assert res["has_more"] is False
    assert res["similar"] == [
        {
            "book_id": "7",
            "title": "Seven",
            "author": "Writer",
            "average_rating": 4.2,
            "ratings_count": 90,
            "cover": "https://images.example/7.jpg",
            "url": f"{BASE}/book/show/7",
        }
    ]


# ----------------------------------------------------------- author_books


def test_author_books_falls_back_to_the_author_page(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = _AUTHOR_PAGE
    res = server.author_books("1", limit=100)
    assert res["author"] == "An Author"
    assert res["author_url"] == f"{BASE}/author/show/9"
    # The count the page's description states, not the 20 it lists.
    assert res["total_works"] == 61
    assert res["returned"] == 20
    # The page links a next page, so more works follow.
    assert res["has_more"] is True
    assert res["note"] == server._AUTHOR_BLOCKED_NOTE
    assert "#499" in res["note"]
    assert res["works"][0] == {
        "book_id": "2767052",
        "title": "The Hunger Games",
        "author": "Suzanne Collins",
        "average_rating": 4.36,
        "ratings_count": 10416162,
        "cover": "https://i.gr-assets.com/images/S/compressed.photo.goodreads.com"
        "/books/1586722975i/2767052._SX50_.jpg",
        "url": f"{BASE}/book/show/2767052-the-hunger-games",
    }
    # In the page's order; the bare title, not the title link's series text.
    assert [w["title"] for w in res["works"][:3]] == [
        "The Hunger Games",
        "Catching Fire",
        "Mockingjay",
    ]
    # A translated edition with three credited names: the first is the author,
    # and a link with no slug still gives the id.
    japanese = res["works"][15]
    assert japanese["book_id"] == "18674682"
    assert japanese["title"] == "ハンガー・ゲーム（上）"
    assert japanese["author"] == "Suzanne Collins"
    assert japanese["url"] == f"{BASE}/book/show/18674682"
    assert japanese["ratings_count"] == 2565
    assert res["works"][-1]["book_id"] == "782593"
    assert all(
        w["book_id"] and w["title"] and w["author"] and w["cover"] and w["url"]
        for w in res["works"]
    )
    assert all(isinstance(w["average_rating"], float) for w in res["works"])
    # The lookup is challenged, the book page gives the author, the works
    # query is tried (and challenged) on its own, then the author page.
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/show/1.xml"),
        ("POST", "/graphql"),
        ("GET", "/author/list/9"),
    ]


def _no_next_page(page: str) -> str:
    """The page as Goodreads serves the last one: no live "next" link."""
    assert '<a class="next_page"' in page
    return page.replace('<a class="next_page"', '<span class="next_page disabled"')


@pytest.mark.parametrize(
    ("limit", "next_page", "returned", "has_more"),
    [
        pytest.param(5, True, 5, True, id="stopped-with-a-next-page"),
        pytest.param(5, False, 5, True, id="stopped-with-works-left-on-the-page"),
        pytest.param(20, False, 20, False, id="stopped-on-the-last-work"),
        pytest.param(100, False, 20, False, id="fewer-than-asked-for"),
        pytest.param(20, True, 20, True, id="page-full-and-a-next-page"),
    ],
)
def test_author_books_fallback_has_more_only_when_works_are_left(
    blocked, limit, next_page, returned, has_more
):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = _AUTHOR_PAGE if next_page else _no_next_page(_AUTHOR_PAGE)
    res = server.author_books("1", limit=limit)
    assert res["returned"] == returned
    assert len(res["works"]) == returned
    assert res["works"][0]["book_id"] == "2767052"
    assert res["has_more"] is has_more


@pytest.mark.parametrize(
    ("limit", "per_page"),
    [pytest.param(7, 7, id="the-limit"), pytest.param(500, 100, id="capped")],
)
def test_author_books_fallback_asks_the_page_for_the_limit_in_one_request(
    monkeypatch, limit, per_page
):
    """One request, sized to the call: the page is never walked."""
    lookup = {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "primaryContributorEdge": {
                "node": {"id": "kca://author/9", "name": "An Author",
                         "webUrl": f"{BASE}/author/show/9.An_Author"}
            },
        }
    }
    gets: list[tuple[str, dict[str, Any]]] = []

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return lookup
        raise GraphQLBlocked("blocked")

    def get(url: str, **kwargs: Any) -> httpx.Response:
        gets.append((url, kwargs))
        return httpx.Response(200, text=_AUTHOR_PAGE)

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", get)
    res = server.author_books("1", limit=limit)
    assert gets == [("/author/list/9", {"params": {"per_page": per_page}})]
    assert res["author"] == "An Author"
    assert res["returned"] == min(per_page, 20)
    assert res["note"] == server._AUTHOR_BLOCKED_NOTE


def test_author_books_falls_back_when_only_the_works_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered (with the author's link); the works POST was
    challenged."""
    _, pages, sent = blocked
    pages["/author/list/9"] = _AUTHOR_PAGE

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.author_books("1", limit=3)
    assert res["author"] == "An Author"
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert res["note"] == server._AUTHOR_BLOCKED_NOTE
    assert sent == [("GET", "/author/list/9")]


def test_author_books_without_an_author_link_raises_the_block(blocked, monkeypatch):
    _, _, sent = blocked
    lookup = {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "primaryContributorEdge": {"node": {"id": "kca://author/9", "name": "An Author"}},
        }
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return lookup
        raise GraphQLBlocked(client_mod.GRAPHQL_BLOCKED_MESSAGE)

    monkeypatch.setattr(server.gr, "graphql", graphql)
    with pytest.raises(GraphQLBlocked, match="now blocks"):
        server.author_books("1")
    assert sent == []


def test_author_books_on_a_page_without_works_raises(blocked):
    """No works on the page is not "this author has no books"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = "<html><body>Nothing here</body></html>"
    with pytest.raises(ValueError, match="No works list on the author page '/author/list/9'"):
        server.author_books("1")


def test_author_books_on_a_page_with_unreadable_rows_raises(blocked):
    """Rows whose title link no longer matches are not "no books" either."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = _AUTHOR_PAGE.replace(
        'class="bookTitle"', 'class="bookTitle extra"'
    )
    with pytest.raises(ValueError, match="No works list on the author page"):
        server.author_books("1")


def _author_row(body: str) -> str:
    return f'<tr itemscope itemtype="http://schema.org/Book">{body}</tr>\n'


def test_author_books_fallback_reads_bare_rows_with_nulls(blocked):
    """A row with no book link is not a work; a work with no cover title,
    author, rating or cover still is one, with nulls. Entities are decoded,
    and one rating reads as singular."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = (
        "<html><head><meta content='An Author has 1 book on Goodreads with 1 "
        "ratings.' name='description'></head><body><table>"
        + _author_row('<td><a class="authorName" href="/author/show/9">'
                      '<span itemprop="name">No link</span></a></td>')
        + _author_row(
            '<td><a title="Tom &amp; Jerry" href="/book/show/7-tom">'
            '<img alt="x" class="bookCover" src="https://images.example/7.jpg?a=1&amp;b=2" />'
            '</a></td><td><a class="bookTitle" href="/book/show/7-tom">'
            "<span itemprop='name'>Tom &amp; Jerry (Arc, #1)</span></a>"
            '<a class="authorName" itemprop="url" href="/author/show/9">'
            '<span itemprop="name"> Ann &amp; Co </span></a>'
            "<span class=\"minirating\"> 4.00 avg rating \u2014 1 rating</span></td>"
        )
        + _author_row(
            '<td><a class="bookTitle" itemprop="url" href="/book/show/8.Eight?x=1&amp;y=2">'
            "\n<span itemprop='name'>Eight <i>Ways</i></span>\n</a></td>"
        )
        + "</table></body></html>"
    )
    res = server.author_books("1", limit=10)
    assert res["works"] == [
        {
            "book_id": "7",
            "title": "Tom & Jerry",
            "author": "Ann & Co",
            "average_rating": 4.0,
            "ratings_count": 1,
            "cover": "https://images.example/7.jpg?a=1&b=2",
            "url": f"{BASE}/book/show/7-tom",
        },
        {
            "book_id": "8",
            "title": "Eight Ways",
            "author": None,
            "average_rating": None,
            "ratings_count": None,
            "cover": None,
            "url": f"{BASE}/book/show/8.Eight?x=1&y=2",
        },
    ]
    assert res["total_works"] == 1
    assert res["returned"] == 2
    assert res["has_more"] is False


def test_author_books_fallback_total_is_null_when_the_page_states_none(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/author/list/9"] = _AUTHOR_PAGE.replace("has 61 books on Goodreads", "")
    res = server.author_books("1", limit=2)
    assert res["total_works"] is None
    assert res["returned"] == 2


def test_author_books_keeps_graphql_when_it_answers(monkeypatch):
    """No challenge: the GraphQL result is returned as before, with no note
    and no page read."""
    node = {
        "stats": {"averageRating": 4.2, "ratingsCount": 90},
        "bestBook": {
            "legacyId": 7,
            "title": "Seven",
            "webUrl": f"{BASE}/book/show/7",
            "imageUrl": "https://images.example/7.jpg",
            "primaryContributorEdge": {"node": {"name": "An Author"}},
        },
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        return {
            "getWorksByContributor": {
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False, "nextPageToken": None},
                "edges": [{"node": node}],
            }
        }

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the page must not be read when GraphQL answers")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = server.author_books("1", limit=5)
    assert "note" not in res
    assert res["total_works"] == 1
    assert res["returned"] == 1
    assert res["has_more"] is False
    assert res["works"] == [
        {
            "book_id": "7",
            "title": "Seven",
            "author": "An Author",
            "average_rating": 4.2,
            "ratings_count": 90,
            "cover": "https://images.example/7.jpg",
            "url": f"{BASE}/book/show/7",
        }
    ]


# ----------------------------------------------------------- get_editions


def test_get_editions_falls_back_to_the_editions_page(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=2792775)
    pages["/work/editions/2792775"] = _EDITIONS_PAGE
    res = server.get_editions("1", limit=100)
    assert res["book_id"] == "1"
    assert res["title"] == "A Book: Complete"
    # The count the page's "Showing" line states, not the 35 it lists.
    assert res["total_editions"] == 532
    assert res["returned"] == 35
    # The page links a next page, so more editions follow.
    assert res["has_more"] is True
    assert res["note"] == server._EDITIONS_BLOCKED_NOTE
    assert "#499" in res["note"]
    assert res["editions"][0] == {
        "book_id": "2767052",
        "title": "The Hunger Games (The Hunger Games, #1)",
        "cover": "https://i.gr-assets.com/images/S/compressed.photo.goodreads.com"
        "/books/1586722975l/2767052._SX50_.jpg",
        "format": "Hardcover",
        "publisher": "Scholastic Press",
        "publication_time": None,
        "publication_date": "2008-10-14",
        "isbn13": "9780439023481",
        "pages": 374,
        "language": "English",
        "url": f"{BASE}/book/show/2767052-the-hunger-games",
    }
    by_id = {e["book_id"]: e for e in res["editions"]}
    # A Kindle edition: no ISBN on the page.
    assert by_id["18626858"]["format"] == "Kindle Edition"
    assert by_id["18626858"]["isbn13"] is None
    # "Published 2009", the year alone: no day to give. The edition note
    # before the format ("Spanish edition, Paperback, 396 pages") is not it.
    assert by_id["6596839"]["publication_date"] is None
    assert by_id["6596839"]["publisher"] == "Molino"
    assert by_id["6596839"]["format"] == "Paperback"
    assert by_id["6596839"]["pages"] == 396
    assert by_id["6596839"]["language"] == "Spanish"
    # A link with no slug still gives the id.
    assert by_id["9156663"]["url"] == f"{BASE}/book/show/9156663"
    assert by_id["9156663"]["language"] == "Arabic"
    assert res["editions"][-1]["book_id"] == "3544003"
    assert res["editions"][-1]["format"] == "Audio CD"
    assert all(
        e["book_id"] and e["title"] and e["cover"] and e["format"] and e["url"]
        for e in res["editions"]
    )
    assert all(e["publication_time"] is None for e in res["editions"])
    # The lookup is challenged, the book page gives the work, the editions
    # query is tried (and challenged) on its own, then the editions page.
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/show/1.xml"),
        ("POST", "/graphql"),
        ("GET", "/work/editions/2792775"),
    ]


@pytest.mark.parametrize(
    ("limit", "next_page", "returned", "has_more"),
    [
        pytest.param(5, True, 5, True, id="stopped-with-a-next-page"),
        pytest.param(5, False, 5, True, id="stopped-with-editions-left-on-the-page"),
        pytest.param(35, False, 35, False, id="stopped-on-the-last-edition"),
        pytest.param(100, False, 35, False, id="fewer-than-asked-for"),
        pytest.param(35, True, 35, True, id="past-30-and-a-next-page"),
    ],
)
def test_get_editions_fallback_has_more_only_when_editions_are_left(
    blocked, limit, next_page, returned, has_more
):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=2792775)
    pages["/work/editions/2792775"] = (
        _EDITIONS_PAGE if next_page else _no_next_page(_EDITIONS_PAGE)
    )
    res = server.get_editions("1", limit=limit)
    assert res["returned"] == returned
    assert len(res["editions"]) == returned
    assert res["editions"][0]["book_id"] == "2767052"
    assert res["has_more"] is has_more


@pytest.mark.parametrize(
    ("limit", "per_page"),
    [
        pytest.param(35, 35, id="past-30"),
        pytest.param(500, 100, id="capped"),
    ],
)
def test_get_editions_fallback_asks_the_page_for_the_limit_in_one_request(
    monkeypatch, limit, per_page
):
    """One request, sized to the call: the page is never walked."""
    gets: list[tuple[str, dict[str, Any]]] = []

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        raise GraphQLBlocked("blocked")

    def get(url: str, **kwargs: Any) -> httpx.Response:
        gets.append((url, kwargs))
        return httpx.Response(200, text=_EDITIONS_PAGE)

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", get)
    res = server.get_editions("1", limit=limit)
    assert gets == [("/work/editions/2792775", {"params": {"per_page": per_page}})]
    assert res["title"] == "A Book"
    assert res["returned"] == 35
    assert res["note"] == server._EDITIONS_BLOCKED_NOTE


def test_get_editions_falls_back_when_only_the_editions_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered (with the work's legacy id); the editions POST was
    challenged."""
    _, pages, sent = blocked
    pages["/work/editions/2792775"] = _EDITIONS_PAGE

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.get_editions("1", limit=3)
    assert res["title"] == "A Book"
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert res["note"] == server._EDITIONS_BLOCKED_NOTE
    assert sent == [("GET", "/work/editions/2792775")]


def test_get_editions_without_a_work_id_raises_the_block(blocked):
    _, pages, sent = blocked
    pages["/book/show/1.xml"] = _book_page(work_legacy_id=None)
    with pytest.raises(GraphQLBlocked, match="now blocks"):
        server.get_editions("1")
    assert not [s for s in sent if s[1].startswith("/work/editions/")]


def test_get_editions_on_a_page_without_editions_raises(blocked):
    """No editions on the page is not "this book has no editions"."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = "<html><body>Nothing here</body></html>"
    with pytest.raises(
        ValueError, match="No editions list on the editions page '/work/editions/11'"
    ):
        server.get_editions("1")


def test_get_editions_on_a_page_with_unreadable_blocks_raises(blocked):
    """Blocks whose title link no longer matches are not "no editions" either."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = _EDITIONS_PAGE.replace(
        'class="bookTitle"', 'class="bookTitle extra"'
    )
    with pytest.raises(ValueError, match="No editions list on the editions page"):
        server.get_editions("1")


def _edition_block(rows: str, details: str = "", cover: str = "") -> str:
    return (
        f'<div class="elementList clearFix">{cover}<div class="editionData">'
        f'{rows}<div class="moreDetails hideDetails">{details}</div></div></div>\n'
    )


def _edition_detail(label: str, value: str) -> str:
    return (
        f'<div class="dataRow"><div class="dataTitle">{label}</div>'
        f'<div class="dataValue">{value}</div></div>'
    )


def test_get_editions_fallback_reads_bare_blocks_with_nulls(blocked):
    """A block with no book link is not an edition; an edition with no
    cover, date, publisher, format, pages, ISBN or language still is one,
    with nulls. Entities are decoded; a date that is no real day or names no
    month, an ISBN-10 alone and a format with no page count read as such."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = (
        "<html><body><span>Showing 1-4 of 4</span>"
        + _edition_block('<div class="dataRow">No link</div>')
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/7-tom">'
            "Tom &amp; Jerry (Arc, #1)</a></div>"
            '<div class="dataRow">Expected publication March 3rd 2031 by Ann &amp; Co</div>'
            '<div class="dataRow">Paperback</div>',
            _edition_detail(
                "ISBN:", '9780000000007 <span class="greyText">(ISBN10: 0000000007)</span>'
            )
            + _edition_detail("Edition language:", "French"),
            cover='<div class="leftAlignedImage"><a href="/book/show/7-tom">'
            '<img alt="x" src="https://images.example/7.jpg?a=1&amp;b=2" /></a></div>',
        )
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/8.Eight?x=1&amp;y=2">'
            "\nEight <i>Ways</i>\n</a></div>"
            '<div class="dataRow">Published Spring 2nd 2010</div>'
        )
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/9">Nine</a></div>'
            '<div class="dataRow">Published February 30th 2010</div>'
            '<div class="dataRow">1 page</div>',
            _edition_detail("ISBN:", '<span class="greyText">(ISBN10: 0000000009)</span>'),
        )
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/10">Ten</a></div>'
            '<div class="dataRow">Published by A Press</div>'
            '<div class="dataRow">First Edition, Hardcover, 12 pages</div>'
        )
        + "</body></html>"
    )
    res = server.get_editions("1", limit=10)
    nulls = {
        "cover": None,
        "format": None,
        "publisher": None,
        "publication_time": None,
        "publication_date": None,
        "isbn13": None,
        "pages": None,
        "language": None,
    }
    assert res["editions"] == [
        {
            "book_id": "7",
            "title": "Tom & Jerry (Arc, #1)",
            "cover": "https://images.example/7.jpg?a=1&b=2",
            "format": "Paperback",
            "publisher": "Ann & Co",
            "publication_time": None,
            "publication_date": "2031-03-03",
            "isbn13": "9780000000007",
            "pages": None,
            "language": "French",
            "url": f"{BASE}/book/show/7-tom",
        },
        {
            **nulls,
            "book_id": "8",
            "title": "Eight Ways",
            "url": f"{BASE}/book/show/8.Eight?x=1&y=2",
        },
        {**nulls, "book_id": "9", "title": "Nine", "pages": 1, "url": f"{BASE}/book/show/9"},
        {
            **nulls,
            "book_id": "10",
            "title": "Ten",
            "format": "Hardcover",
            "publisher": "A Press",
            "pages": 12,
            "url": f"{BASE}/book/show/10",
        },
    ]
    assert res["total_editions"] == 4
    assert res["returned"] == 4
    assert res["has_more"] is False


@pytest.mark.parametrize(
    "text, day",
    [
        ("January 1st 2020", "2020-01-01"),
        ("May 2nd 2020", "2020-05-02"),
        ("March 3rd 2020", "2020-03-03"),
        ("October 14th 2008", "2008-10-14"),
    ],
)
def test_an_edition_day_is_read_with_each_ordinal_ending(text, day):
    assert server._edition_day(text) == day


def test_get_editions_fallback_ignores_a_title_link_above_the_first_block(blocked):
    """Markup before the first edition block is page chrome, never an
    edition, even when it holds a link shaped like one."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = (
        '<html><body><h1><a class="bookTitle" href="/book/show/1">Header</a></h1>'
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/7">Seven</a></div>'
        )
        + "</body></html>"
    )
    res = server.get_editions("1", limit=10)
    assert [e["book_id"] for e in res["editions"]] == ["7"]


def test_get_editions_fallback_reads_empty_rows_and_values_as_null(blocked):
    """An empty data row is no format (and no crash), and a "more details"
    value with no text is null, not an empty string."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = (
        "<html><body>"
        + _edition_block(
            '<div class="dataRow"><a class="bookTitle" href="/book/show/7">Seven</a></div>'
            '<div class="dataRow"> </div>',
            _edition_detail("Edition language:", " <span></span> "),
        )
        + "</body></html>"
    )
    res = server.get_editions("1", limit=10)
    [edition] = res["editions"]
    assert edition["format"] is None
    assert edition["language"] is None

def test_get_editions_fallback_total_is_null_when_the_page_states_none(blocked):
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page()
    pages["/work/editions/11"] = _EDITIONS_PAGE.replace("Showing 1-35 of 532", "")
    res = server.get_editions("1", limit=2)
    assert res["total_editions"] is None
    assert res["returned"] == 2


def test_get_editions_keeps_graphql_when_it_answers(monkeypatch):
    """No challenge: the GraphQL result is returned as before, with no note
    and no page read."""

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        return {
            "getEditions": {
                "totalCount": 1,
                "pageInfo": {"hasNextPage": False, "nextPageToken": None},
                "edges": [{"node": {"legacyId": 7, "title": "Seven"}}],
            }
        }

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the page must not be read when GraphQL answers")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = server.get_editions("1", limit=5)
    assert "note" not in res
    assert res["total_editions"] == 1
    assert res["returned"] == 1
    assert res["has_more"] is False
    assert res["editions"][0]["book_id"] == "7"
    assert res["editions"][0]["title"] == "Seven"


# ------------------------------------------- a later page is challenged


_IDS_LOOKUP = {
    "getBookByLegacyId": {
        "legacyId": 1,
        "id": "kca://book/1",
        "title": "A Book",
        "work": {"id": "kca://work/1", "legacyId": 2792775},
        "primaryContributorEdge": {
            "node": {
                "id": "kca://author/9",
                "name": "An Author",
                "webUrl": f"{BASE}/author/show/9",
            }
        },
        "bookSeries": [
            {"series": {"id": "kca://series/5", "title": "Arc", "webUrl": _SERIES_URL}}
        ],
    }
}


def _two_page_graphql(connection: str, *, second_blocked: bool):
    """A GraphQL fake whose lookup answers and whose `connection` has two
    pages of one edge each. The second is challenged when `second_blocked`.
    Returns the fake and the cursors it was asked for."""
    cursors: list[str | None] = []

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_IDS:
            return _IDS_LOOKUP
        after = variables["pagination"].get("after")
        cursors.append(after)
        if after is None:
            return {
                connection: {
                    "pageInfo": {"hasNextPage": True, "nextPageToken": "2"},
                    "edges": [{"node": {"legacyId": 7, "title": "Seven", "bestBook": {"title": "Seven"}}}],
                }
            }
        if second_blocked:
            raise GraphQLBlocked("blocked")
        return {
            connection: {
                "pageInfo": {"hasNextPage": False, "nextPageToken": None},
                "edges": [{"node": {"legacyId": 8, "title": "Eight"}}],
            }
        }

    return graphql, cursors


@pytest.mark.parametrize(
    ("tool", "connection", "items"),
    [
        pytest.param(server.similar_books, "getSimilarBooks", "similar", id="similar_books"),
        pytest.param(server.author_books, "getWorksByContributor", "works", id="author_books"),
        pytest.param(server.get_editions, "getEditions", "editions", id="get_editions"),
        pytest.param(server.book_lists, "getBookListsOfBook", "lists", id="book_lists"),
    ],
)
@pytest.mark.parametrize(
    "second_blocked", [True, False], ids=["page-2-challenged", "page-2-answered"]
)
def test_a_challenge_on_a_later_page_keeps_what_was_read(
    monkeypatch, tool, connection, items, second_blocked
):
    """The shared rule (#514), through the shared walker: a challenged page 2
    ends the walk, page 1 stands, `has_more` is true and the note says why.
    No page is read in its place. When page 2 answers, the walk is whole and
    carries no note."""
    graphql, cursors = _two_page_graphql(connection, second_blocked=second_blocked)

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a later-page challenge must not read a page")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = tool("1", limit=100)
    assert cursors == [None, "2"]
    if second_blocked:
        assert res["returned"] == 1
        assert len(res[items]) == 1
        assert res["has_more"] is True
        assert res["note"] == server._CUT_SHORT_NOTE
    else:
        assert res["returned"] == 2
        assert res["has_more"] is False
        assert "note" not in res


def test_a_challenge_on_the_first_page_still_raises_from_the_walker(monkeypatch):
    """The tool decides what a blocked first page means, so the walker
    raises it rather than return an empty, cut-short list."""

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    with pytest.raises(GraphQLBlocked):
        server._paginated_graphql_edges("Q", "conn", {}, 5)


def test_series_books_reads_the_series_page_when_a_later_page_is_challenged(
    blocked, monkeypatch
):
    """The documented exception to the rule (#514): the series page holds up
    to 100 works, as many as the limit allows, so it beats the one page
    GraphQL sent."""
    _, pages, sent = blocked
    pages["/series/73758"] = _SERIES_PAGE
    graphql, cursors = _two_page_graphql("getWorksForSeries", second_blocked=True)
    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.series_books("1", limit=100)
    assert cursors == [None, "2"]
    assert res["returned"] == 8
    assert res["has_more"] is False
    assert res["note"] == server._SERIES_BLOCKED_NOTE
    assert sent == [("GET", "/series/73758")]


@pytest.mark.parametrize(
    "page",
    [None, "<html></html>", httpx.ConnectError("down")],
    ids=["http-error", "no-series-list", "transport-error"],
)
def test_series_books_keeps_what_was_read_when_the_series_page_fails(
    monkeypatch, page
):
    graphql, _ = _two_page_graphql("getWorksForSeries", second_blocked=True)

    def get(url: str, **kwargs: Any) -> httpx.Response:
        if isinstance(page, Exception):
            raise page
        request = httpx.Request("GET", f"{BASE}{url}")
        response = httpx.Response(
            404 if page is None else 200, text=page or "", request=request
        )
        response.raise_for_status()
        return response

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", get)
    res = server.series_books("1", limit=100)
    assert res["returned"] == 1
    assert [book["title"] for book in res["books"]] == ["Seven"]
    assert res["has_more"] is True
    assert res["note"] == server._CUT_SHORT_NOTE


@pytest.mark.parametrize(
    "error",
    [server.WAFChallenge("challenged"), server.LoginRequired("sign in")],
    ids=["waf", "login"],
)
def test_series_books_keeps_what_was_read_when_the_series_page_is_walled(
    monkeypatch, error
):
    graphql, _ = _two_page_graphql("getWorksForSeries", second_blocked=True)

    def get(url: str, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", get)
    res = server.series_books("1", limit=100)
    assert res["returned"] == 1
    assert res["note"] == server._CUT_SHORT_NOTE


def test_series_books_keeps_what_was_read_when_the_series_has_no_page_link(
    monkeypatch,
):
    graphql, _ = _two_page_graphql("getWorksForSeries", second_blocked=True)
    ids = server._book_ids(_IDS_LOOKUP["getBookByLegacyId"])
    ids["series_memberships"][0]["url"] = None
    monkeypatch.setattr(server, "_book_ids_or_page", lambda book_id: ids)
    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.series_books("1", limit=100)
    assert res["returned"] == 1
    assert res["has_more"] is True
    assert res["note"] == server._CUT_SHORT_NOTE


def test_a_page_with_no_edges_is_read_as_empty(monkeypatch):
    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {"conn": {"pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(server.gr, "graphql", graphql)
    assert server._paginated_graphql_edges("Q", "conn", {}, 5) == (
        [],
        False,
        None,
        False,
    )


def test_series_books_keeps_both_graphql_pages_when_neither_is_challenged(monkeypatch):
    graphql, cursors = _two_page_graphql("getWorksForSeries", second_blocked=False)

    def no_page(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the series page must not be read when GraphQL answers")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    monkeypatch.setattr(server.gr, "get", no_page)
    res = server.series_books("1", limit=100)
    assert cursors == [None, "2"]
    assert res["returned"] == 2
    assert res["has_more"] is False
    assert "note" not in res


# ---------------------------------------------------------- popular_books


def test_popular_books_falls_back_to_the_chart_page(blocked):
    _, pages, sent = blocked
    pages["/book/popular_by_date/2025"] = _chart_page("works-by-release-date-2025")
    res = server.popular_books(2025, limit=2)
    assert res["returned"] == 2
    assert res["has_more"] is True
    assert "#499" in res["note"]
    assert res["books"][0] == {
        "rank": 1,
        "count": 999,
        "book_id": "101",
        "title": "Chart Book 1",
        "author": "Writer 1",
        "average_rating": 4.5,
        "ratings_count": 100,
        "cover": "https://images.example/1.jpg",
        "url": f"{BASE}/book/show/101",
    }
    assert sent == [("POST", "/graphql"), ("GET", "/book/popular_by_date/2025")]


def test_popular_books_returns_the_chart_page_when_more_is_asked_for(blocked):
    """A later page needs GraphQL: the page's entries stand, has_more stays
    true. The later page is asked for on its own, and its challenge ends the
    walk."""
    _, pages, sent = blocked
    pages["/book/popular_by_date/2025"] = _chart_page("works-by-release-date-2025")
    res = server.popular_books(2025, limit=20)
    assert res["returned"] == 2
    assert res["has_more"] is True
    assert "note" in res
    assert sent == [
        ("POST", "/graphql"),
        ("GET", "/book/popular_by_date/2025"),
        ("POST", "/graphql"),
    ]


def test_popular_books_notes_a_block_that_starts_after_the_first_page(monkeypatch):
    """GraphQL answered page 1 and was blocked on page 2."""
    edge = {
        "rank": 1,
        "count": 5,
        "node": {"__typename": "Book", "legacyId": 7, "title": "Seven"},
    }
    answers = iter(
        [{"getTopList": {"edges": [edge], "pageInfo": {"hasNextPage": True, "nextPageToken": "t"}}}]
    )

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        for answer in answers:
            return answer
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.popular_books(2025, limit=10)
    assert res["returned"] == 1
    assert res["has_more"] is True
    assert "#499" in res["note"]


def test_popular_books_carries_no_note_when_graphql_answers(monkeypatch):
    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {"getTopList": {"edges": [], "pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(server.gr, "graphql", graphql)
    assert "note" not in server.popular_books(2025, limit=5)


def test_popular_books_reads_the_month_chart_page(blocked):
    _, pages, sent = blocked
    pages["/book/popular_by_date/2025/12"] = _chart_page("books-by-release-date-2025-12")
    res = server.popular_books(2025, 12, limit=1)
    assert res["returned"] == 1
    assert ("GET", "/book/popular_by_date/2025/12") in sent


def test_popular_books_names_a_chart_the_page_does_not_have(blocked):
    _, pages, _ = blocked
    pages["/book/popular_by_date/3000"] = _next_data_page({"ROOT_QUERY": {}})
    with pytest.raises(ValueError, match="no popular-by-date chart for 3000"):
        server.popular_books(3000, limit=5)


def test_popular_books_names_a_month_chart_the_page_does_not_have(blocked):
    _, pages, _ = blocked
    pages["/book/popular_by_date/3000/2"] = _next_data_page({"ROOT_QUERY": {}})
    with pytest.raises(ValueError, match="no popular-by-date chart for 3000-02"):
        server.popular_books(3000, 2, limit=5)


def test_popular_books_names_a_chart_page_without_apollo_state(blocked):
    _, pages, _ = blocked
    pages["/book/popular_by_date/2025"] = _next_data_page({})
    with pytest.raises(ValueError, match="No apolloState"):
        server.popular_books(2025, limit=5)


def test_popular_books_reads_a_page_whose_edges_are_null(monkeypatch):
    """Goodreads can send `edges: null` rather than an empty list."""

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {"getTopList": {"edges": None, "pageInfo": {"hasNextPage": False}}}

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.popular_books(2025, limit=5)
    assert res["books"] == []
    assert res["returned"] == 0
    assert res["has_more"] is False


def test_get_reviews_carries_no_note_when_graphql_answers(monkeypatch):
    review = {
        "spoilerStatus": False,
        "creator": {"name": "Reader"},
        "text": "Fine.",
    }

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_BY_LEGACY:
            return {
                "getBookByLegacyId": {
                    "legacyId": 1,
                    "title": "A Book",
                    "work": {"id": "kca://work/1"},
                }
            }
        return {
            "getReviews": {
                "totalCount": 1,
                "edges": [{"node": review}],
                "pageInfo": {"nextPageToken": None},
            }
        }

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.get_reviews("1", limit=5)
    assert res["returned"] == 1
    assert "note" not in res


_LOOKUP = {
    "getBookByLegacyId": {
        "legacyId": 1,
        "title": "A Book",
        "work": {"id": "kca://work/1"},
    }
}


def test_get_reviews_falls_back_when_only_the_reviews_post_is_challenged(
    blocked, monkeypatch
):
    """The lookup answered; the reviews POST was challenged."""
    _, pages, _ = blocked
    pages["/book/show/1.xml"] = _book_page(reviews=3, next_token="t")

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_BY_LEGACY:
            return _LOOKUP
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.get_reviews("1", limit=50)
    assert res["returned"] == 3
    assert res["has_more"] is True
    assert "#499" in res["note"]


def test_get_reviews_keeps_the_reviews_read_when_a_later_page_is_challenged(
    monkeypatch,
):
    edge = {"node": {"spoilerStatus": False, "creator": {"name": "R"}, "text": "x"}}
    answers = iter(
        [
            {
                "getReviews": {
                    "totalCount": 99,
                    "edges": [edge, edge],
                    "pageInfo": {"nextPageToken": "t"},
                }
            }
        ]
    )

    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_BY_LEGACY:
            return _LOOKUP
        for answer in answers:
            return answer
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    res = server.get_reviews("1", limit=50)
    assert res["returned"] == 2
    assert res["has_more"] is True
    assert "#499" in res["note"]


def test_get_reviews_filter_with_a_challenged_reviews_post_raises(monkeypatch):
    def graphql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query == server._Q_BOOK_BY_LEGACY:
            return _LOOKUP
        raise GraphQLBlocked("blocked")

    monkeypatch.setattr(server.gr, "graphql", graphql)
    with pytest.raises(GraphQLBlocked):
        server.get_reviews("1", min_rating=4)
