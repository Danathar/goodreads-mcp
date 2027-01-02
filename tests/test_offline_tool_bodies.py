"""Offline tests for the tool bodies only the live suite executes.

Every assertion here is about what a tool *assembles* — the request it sends,
the fields it copies out of a response, the arithmetic it does, the order it
returns things in. That work is deterministic, but until now the only tests
that ran it were the live ones under ``tests/e2e``, which are skipped unless
``GOODREADS_LIVE=1``. The offline suite CI gates on executed none of these
bodies, so a mis-copied field or an inverted sort shipped green.

These tests stay offline: ``gr.get`` and ``gr.graphql`` are replaced with
fakes that answer from fixtures, so the response *shapes* still come from the
live suite's territory while the assembly logic is checked here. The last
section does the same for the two client lines every tool leans on -- the lazy
transport and the GraphQL-config cache -- which no offline test reached either.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from goodreads_mcp import server
from goodreads_mcp.client import BASE, GoodreadsClient, GraphQLError
from tests._graphql_selection import prune, selection


class _Response:
    """Minimal stand-in for the httpx response ``gr.get`` returns."""

    def __init__(self, payload: Any = None, text: str = ""):
        self._payload = payload
        self.text = text

    def json(self) -> Any:
        return self._payload


class _Get:
    """Stand-in for ``server.gr.get`` that records every call."""

    def __init__(self, response: _Response):
        self.response = response
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, **kw) -> _Response:
        self.calls.append((url, kw.get("params") or {}))
        return self.response


class _Graphql:
    """Stand-in for ``server.gr.graphql`` that answers per query document.

    Keying on the query constant (rather than a fixed response order) lets the
    real ``_resolve_book_ids`` and ``_paginated_graphql_edges`` run, so these
    tests cover the tool body *and* the wiring between it and the helpers.

    Each response is pruned to the fields its query selects, as the server
    would answer, so a field dropped from a ``_Q_*`` document goes missing here
    too instead of arriving from the fixture.
    """

    def __init__(self, pages: dict[str, list[dict[str, Any]]]):
        self.pages = {q: list(v) for q, v in pages.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((query, variables))
        queued = self.pages.get(query)
        if not queued:
            raise AssertionError(f"unexpected graphql call for query: {query[:40]!r}")
        return prune(queued.pop(0), selection(query))

    def variables_for(self, query: str) -> list[dict[str, Any]]:
        return [v for q, v in self.calls if q == query]


_BOOK_IDS_RESPONSE = {
    "getBookByLegacyId": {
        "id": "kca://book/1",
        "legacyId": 1,
        "title": "A Book",
        "titleComplete": "A Book: Complete",
        "work": {"id": "kca://work/1"},
        "primaryContributorEdge": {
            "node": {
                "id": "kca://author/9",
                "name": "An Author",
                "webUrl": "https://www.goodreads.com/author/show/9",
            }
        },
        "bookSeries": [
            {"series": {"id": "kca://series/5", "title": "Arc"}}
        ],
    }
}


def _book_node(legacy_id: int, title: str, rating: float) -> dict[str, Any]:
    return {
        "legacyId": legacy_id,
        "title": title,
        "imageUrl": f"https://images.example/{legacy_id}.jpg",
        "webUrl": f"https://www.goodreads.com/book/show/{legacy_id}",
        "primaryContributorEdge": {"node": {"name": f"Author {legacy_id}"}},
        "work": {"stats": {"averageRating": rating, "ratingsCount": legacy_id * 10}},
    }


def _work_node(legacy_id: int, title: str, rating: float) -> dict[str, Any]:
    return {
        "bestBook": {
            "legacyId": legacy_id,
            "title": title,
            "imageUrl": f"https://images.example/{legacy_id}.jpg",
            "webUrl": f"https://www.goodreads.com/book/show/{legacy_id}",
            "primaryContributorEdge": {"node": {"name": f"Author {legacy_id}"}},
        },
        "stats": {"averageRating": rating, "ratingsCount": legacy_id * 10},
    }


def _page(edges: list[dict[str, Any]], **page_info: Any) -> dict[str, Any]:
    info = {"hasNextPage": False, "nextPageToken": None}
    total = page_info.pop("totalCount", None)
    info.update(page_info)
    page: dict[str, Any] = {"edges": edges, "pageInfo": info}
    if total is not None:
        page["totalCount"] = total
    return page


def test_the_graphql_fake_answers_only_what_each_query_selects():
    """`_Graphql` prunes fixtures to the query's selection set; check the reader
    on every real query document and on known answers, so it cannot drift into
    letting everything through."""
    documents = [name for name in vars(server) if name.startswith("_Q_")]
    assert len(documents) >= 9
    for name in documents:
        assert selection(getattr(server, name)).fields, name

    sel = selection("query($id: ID!){ a(x: { y: $id }){ b ... on T { c } ... on U { d } } }")
    response = {
        "a": [
            {"__typename": "T", "b": 1, "c": 2, "d": 3, "e": 4},
            {"b": 1, "c": 2, "d": 3, "e": 4},
        ],
        "z": 0,
    }
    assert prune(response, sel) == {"a": [{"b": 1, "c": 2}, {"b": 1, "c": 2, "d": 3}]}
    for unmodeled in ("{ a: b }", "{ ...F }", "{ a @skip(if: true) }", "{ a } { b }"):
        with pytest.raises(ValueError):
            selection(unmodeled)


# ------------------------------------------------------------- search_books


def test_search_books_normalizes_the_autocomplete_payload(monkeypatch):
    payload = [
        {
            "bookId": "54493401",
            "title": "Project Hail Mary",
            "author": {"name": "Andy Weir"},
            "avgRating": "4.51",
            "ratingsCount": 1234,
            "numPages": 476,
            "imageUrl": "https://images.example/phm.jpg",
            "bookUrl": "/book/show/54493401-project-hail-mary",
            "description": {"html": "A <b>lone</b> astronaut &amp; a problem."},
        }
    ]
    get = _Get(_Response(payload))
    monkeypatch.setattr(server.gr, "get", get)

    results = server.search_books("project hail mary")

    assert get.calls == [
        ("/book/auto_complete", {"format": "json", "q": "project hail mary"})
    ]
    assert results == [
        {
            "book_id": "54493401",
            "title": "Project Hail Mary",
            "author": "Andy Weir",
            "average_rating": 4.51,
            "ratings_count": 1234,
            "pages": 476,
            "cover": "https://images.example/phm.jpg",
            "url": server.BASE + "/book/show/54493401-project-hail-mary",
            "description": "A lone astronaut & a problem.",
        }
    ]


def test_search_books_truncates_to_max_results(monkeypatch):
    payload = [{"bookId": str(i), "title": f"Book {i}"} for i in range(5)]
    monkeypatch.setattr(server.gr, "get", _Get(_Response(payload)))

    results = server.search_books("anything", max_results=2)

    assert [r["book_id"] for r in results] == ["0", "1"]


def test_search_books_tolerates_a_result_missing_every_optional_field(monkeypatch):
    monkeypatch.setattr(server.gr, "get", _Get(_Response([{"bookId": "7"}])))

    (result,) = server.search_books("anything")

    assert result["author"] is None
    assert result["description"] == ""
    # A missing bookUrl must not produce a link to some other page (BASE alone
    # is the Goodreads home page); SERVER_INSTRUCTIONS says null is explicit.
    assert result["url"] is None


def test_search_books_returns_everything_when_max_results_exceeds_the_payload(
    monkeypatch,
):
    """The autocomplete endpoint answers ~5 matches; a larger ask is not an error."""
    payload = [{"bookId": str(i)} for i in range(5)]
    monkeypatch.setattr(server.gr, "get", _Get(_Response(payload)))

    results = server.search_books("anything", max_results=10)

    assert [r["book_id"] for r in results] == ["0", "1", "2", "3", "4"]


def test_search_books_returns_nothing_for_zero_max_results(monkeypatch):
    get = _Get(_Response([{"bookId": "1"}]))
    monkeypatch.setattr(server.gr, "get", get)

    assert server.search_books("anything", max_results=0) == []


def test_search_books_rejects_a_negative_max_results(monkeypatch):
    """A negative slice bound drops the tail silently: [:-1] returned 4 of 5."""
    get = _Get(_Response([{"bookId": str(i)} for i in range(5)]))
    monkeypatch.setattr(server.gr, "get", get)

    with pytest.raises(ValueError, match="max_results must be zero or greater"):
        server.search_books("anything", max_results=-1)

    assert get.calls == []  # refused before any request went out


def test_search_books_caps_the_description_at_400_characters(monkeypatch):
    long_html = "<p>" + ("x" * 500) + "</p>"
    payload = [{"bookId": "7", "description": {"html": long_html}}]
    monkeypatch.setattr(server.gr, "get", _Get(_Response(payload)))

    (result,) = server.search_books("anything")

    assert result["description"] == "x" * 400


def test_search_books_keeps_a_space_where_the_description_breaks_a_line(
    monkeypatch,
):
    """Goodreads separates blurb lines with <br/>; dropping the tag without a
    space ran them together ("spreading.And the Capitol")."""
    blurb = (
        "<b>Sparks are igniting.<br/>Flames are spreading.<br/>"
        "And the Capitol wants revenge.</b><br/> <br/>Against all odds, "
        "<i>Katniss</i>, has won.<p>Next</p>paragraph."
    )
    payload = [{"bookId": "6148028", "description": {"html": blurb}}]
    monkeypatch.setattr(server.gr, "get", _Get(_Response(payload)))

    (result,) = server.search_books("catching fire")

    assert result["description"] == (
        "Sparks are igniting. Flames are spreading. And the Capitol wants "
        "revenge. Against all odds, Katniss, has won. Next paragraph."
    )


def test_search_books_reads_a_null_description_html_as_empty(monkeypatch):
    payload = [{"bookId": "7", "description": {"html": None}}]
    monkeypatch.setattr(server.gr, "get", _Get(_Response(payload)))

    (result,) = server.search_books("anything")

    assert result["description"] == ""


def test_get_book_get_reviews_and_search_books_clean_the_same_html_alike(
    monkeypatch,
):
    """One HTML-to-text rule: an <i> title followed by punctuation, a split
    word and a blockquote read the same from all three tools."""
    html = (
        "Against all odds. In <i>Catching Fire</i>, the second book is "
        "<i>un</i>conditionally good.<br/>Next<blockquote>quote</blockquote>after."
    )
    expected = (
        "Against all odds. In Catching Fire, the second book is "
        "unconditionally good. Next quote after."
    )

    monkeypatch.setattr(server.gr, "get", _Get(_Response([
        {"bookId": "1", "description": {"html": html}}
    ])))
    (found,) = server.search_books("catching fire")

    apollo = {"Book:1": {"legacyId": 1, "title": "A Book", "description": html}}
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)
    book = server.get_book("1")

    edge = _review_edge("ann", 5)
    edge["node"]["text"] = html
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([edge])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)
    review = server.get_reviews("1", limit=10)["reviews"][0]

    assert found["description"] == expected
    assert book["description"] == expected
    assert review["text"] == expected


# --------------------------------------------------- get_book page fetching


def test_fetch_book_apollo_uses_the_xml_path_that_dodges_the_waf(monkeypatch):
    """The plain HTML page is WAF-gated; only the .xml suffix is served."""
    next_data = {"props": {"pageProps": {"apolloState": {"Book:1": {"title": "A"}}}}}
    html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(next_data)
        + "</script></html>"
    )
    get = _Get(_Response(text=html))
    monkeypatch.setattr(server.gr, "get", get)

    apollo = server._fetch_book_apollo("54493401")

    assert get.calls == [("/book/show/54493401.xml", {})]
    assert apollo == {"Book:1": {"title": "A"}}


def test_fetch_book_apollo_does_not_double_suffix_an_xml_id(monkeypatch):
    next_data = {"props": {"pageProps": {"apolloState": {}}}}
    html = (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(next_data)
        + "</script>"
    )
    get = _Get(_Response(text=html))
    monkeypatch.setattr(server.gr, "get", get)

    server._fetch_book_apollo("54493401.xml")

    assert get.calls == [("/book/show/54493401.xml", {})]


def test_get_book_follows_apollo_references(monkeypatch):
    """Apollo stores nested objects as ``__ref`` pointers, not inline values."""
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "A Book",
            "primaryContributorEdge": {"__ref": "ContributorEdge:1"},
            "work": {"__ref": "Work:1"},
            "bookGenres": [{"genre": {"__ref": "Genre:sf"}}],
            "bookSeries": [{"userPosition": "1", "series": {"__ref": "Series:5"}}],
        },
        "ContributorEdge:1": {"node": {"__ref": "Contributor:9"}},
        "Contributor:9": {"name": "An Author"},
        "Work:1": {"stats": {"averageRating": 4.2, "ratingsCount": 11}},
        "Genre:sf": {"name": "Science Fiction"},
        "Series:5": {"title": "Arc"},
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1")

    assert book["author"] == "An Author"
    assert book["average_rating"] == 4.2
    assert book["genres"] == ["Science Fiction"]
    assert book["series"] == "Arc"


def test_get_book_reads_the_book_s_own_stats_when_the_work_has_none(monkeypatch):
    """The rating comes from the Work; a page whose Work carries no stats
    falls back to the edition's, rather than reporting no rating at all."""
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "A Book",
            "work": {"__ref": "Work:1"},
            "stats": {"averageRating": 3.9, "ratingsCount": 7},
        },
        "Work:1": {"details": {"originalTitle": "A Book"}},
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1")

    assert book["average_rating"] == 3.9
    assert book["ratings_count"] == 7


def test_get_book_returns_first_publication_language_and_identifiers(monkeypatch):
    """A reprint: the edition's date and the work's first publication differ.
    The Work and the language arrive as ``__ref`` pointers, as on a live page."""
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "Le Livre",
            "primaryContributorEdge": {"node": {"__ref": "Contributor:9"}},
            "work": {"__ref": "Work:1"},
            "details": {
                "publicationTime": 1_600_000_000_000,
                "isbn": "0316769177",
                "isbn13": "9780316769174",
                "asin": "B00EXAMPLE",
                "language": {"__ref": "Language:fr"},
            },
        },
        "Contributor:9": {
            "name": "An Author",
            "webUrl": "https://www.goodreads.com/author/show/9.An_Author",
        },
        "Work:1": {
            "details": {
                "publicationTime": -582_656_400_000,
                "originalTitle": "The Book",
            },
            "stats": {"averageRating": 4.2},
        },
        "Language:fr": {"name": "French"},
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1")

    assert book["publication_date"] == "2020-09-13"
    assert book["first_published"] == "1951-07-16"
    assert book["original_title"] == "The Book"
    assert book["language"] == "French"
    assert (book["isbn"], book["isbn13"], book["asin"]) == (
        "0316769177",
        "9780316769174",
        "B00EXAMPLE",
    )
    assert book["author_url"] == "https://www.goodreads.com/author/show/9.An_Author"
    assert book["average_rating"] == 4.2


def test_get_book_leaves_the_newer_fields_null_when_the_page_lacks_them(monkeypatch):
    apollo = {"Book:1": {"legacyId": 1, "title": "A Book", "details": {}}}
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1")

    for field in (
        "first_published",
        "original_title",
        "language",
        "isbn",
        "asin",
        "author_url",
    ):
        assert book[field] is None, field


# -------------------------------------------------------------- get_reviews


def _reviews_book_response() -> dict[str, Any]:
    return {
        "getBookByLegacyId": {
            "legacyId": 1,
            "title": "A Book",
            "titleComplete": "A Book: Complete",
            "work": {"id": "kca://work/1"},
        }
    }


def _review_edge(name: str, rating: int, spoiler: bool = False) -> dict[str, Any]:
    return {
        "node": {
            "rating": rating,
            "text": f"<p>{name} liked it.</p>",
            "spoilerStatus": spoiler,
            "likeCount": len(name),
            "commentCount": rating,
            "createdAt": 1_700_000_000_000,
            "creator": {
                "name": name,
                "webUrl": f"https://www.goodreads.com/user/show/{name}",
            },
            "shelving": {"webUrl": f"https://www.goodreads.com/review/{name}"},
        }
    }


def test_get_reviews_sends_both_star_filters(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    server.get_reviews("1", limit=5, min_rating=4, max_rating=5)

    (variables,) = graphql.variables_for(server._Q_REVIEWS)
    assert variables["filters"] == {
        "resourceType": "WORK",
        "resourceId": "kca://work/1",
        "ratingMin": 4,
        "ratingMax": 5,
    }


def test_get_reviews_omits_star_filters_that_were_not_asked_for(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    server.get_reviews("1", limit=5)

    (variables,) = graphql.variables_for(server._Q_REVIEWS)
    assert "ratingMin" not in variables["filters"]
    assert "ratingMax" not in variables["filters"]


@pytest.mark.parametrize(("sort", "sent"), [("newest", "NEWEST"), ("oldest", "OLDEST")])
def test_get_reviews_sends_the_sort_language_and_search_filters(sort, sent, monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    server.get_reviews("1", limit=5, sort=sort, language="es", search="  ending  ")

    (variables,) = graphql.variables_for(server._Q_REVIEWS)
    assert variables["filters"] == {
        "resourceType": "WORK",
        "resourceId": "kca://work/1",
        "sort": sent,
        "languageCode": "es",
        "searchText": "ending",
    }


def test_get_reviews_sends_no_sort_for_relevance_and_no_blank_search(monkeypatch):
    """Relevance is what Goodreads does unasked, so the default request is
    the one get_reviews always sent; an empty search box sends nothing."""
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    server.get_reviews("1", limit=5, sort="relevance", search="   ")

    (variables,) = graphql.variables_for(server._Q_REVIEWS)
    assert variables["filters"] == {
        "resourceType": "WORK",
        "resourceId": "kca://work/1",
    }


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"sort": "NEWEST"}, "sort must be one of"),
        ({"sort": "popular"}, "sort must be one of"),
        ({"language": "ES"}, "language must be a two-letter lowercase code"),
        ({"language": "spa"}, "language must be a two-letter lowercase code"),
        ({"language": ""}, "language must be a two-letter lowercase code"),
    ],
)
def test_get_reviews_rejects_a_sort_or_language_goodreads_cannot_use(
    kwargs, message, monkeypatch
):
    """Goodreads errors on an unknown sort and answers a misspelled language
    with no reviews, which would read as a book nobody reviewed in it. Both
    are refused before any request is made."""
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match=message):
        server.get_reviews("1", **kwargs)

    assert graphql.calls == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"min_rating": 0}, "min_rating must be between 1 and 5"),
        ({"min_rating": 6}, "min_rating must be between 1 and 5"),
        ({"max_rating": 0}, "max_rating must be between 1 and 5"),
        ({"max_rating": 6}, "max_rating must be between 1 and 5"),
        (
            {"min_rating": 4, "max_rating": 2},
            "min_rating must not be greater than max_rating",
        ),
    ],
)
def test_get_reviews_rejects_a_star_filter_outside_one_to_five(
    kwargs, message, monkeypatch
):
    """Goodreads answers an impossible filter with totalCount null and no
    edges, which the tool would report as returned=0 -- the same shape as a
    book with no reviews. The filter is refused before any request is made."""
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match=message):
        server.get_reviews("1", **kwargs)

    assert graphql.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_rating": 1},
        {"max_rating": 5},
        {"min_rating": 1, "max_rating": 5},
        {"min_rating": 3, "max_rating": 3},
    ],
)
def test_get_reviews_accepts_the_edges_of_the_star_range(kwargs, monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    server.get_reviews("1", limit=5, **kwargs)

    (variables,) = graphql.variables_for(server._Q_REVIEWS)
    for name, key in (("min_rating", "ratingMin"), ("max_rating", "ratingMax")):
        if name in kwargs:
            assert variables["filters"][key] == kwargs[name]


def test_get_reviews_rejects_a_negative_limit_before_the_book_lookup(monkeypatch):
    """A negative limit used to be read as 0, after spending the book lookup."""
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match="limit must be zero or greater"):
        server.get_reviews("1", limit=-1)

    assert graphql.calls == []


def test_get_reviews_accepts_a_zero_limit(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": _page([])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_reviews("1", limit=0)

    assert (result["returned"], result["reviews"]) == (0, [])


def test_get_reviews_reads_null_edges_as_no_reviews(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [{"getReviews": {"edges": None, "pageInfo": None}}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_reviews("1", limit=5)

    assert (result["reviews"], result["has_more"]) == ([], False)


def test_get_reviews_pages_with_the_next_token(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [
                {
                    "getReviews": _page(
                        [_review_edge("ann", 5)],
                        totalCount=2,
                        hasNextPage=True,
                        nextPageToken="page-2",
                    )
                },
                {"getReviews": _page([_review_edge("bob", 3)])},
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_reviews("1", limit=10)

    first, second = graphql.variables_for(server._Q_REVIEWS)
    assert "after" not in first["pagination"]
    assert second["pagination"]["after"] == "page-2"
    assert [r["reviewer"] for r in result["reviews"]] == ["ann", "bob"]
    assert result["total_text_reviews"] == 2
    assert result["returned"] == 2
    assert result["book_id"] == "1"
    assert result["title"] == "A Book: Complete"


def test_get_reviews_drops_spoilers_when_asked(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [
                {
                    "getReviews": _page(
                        [
                            _review_edge("ann", 5, spoiler=True),
                            _review_edge("bob", 4),
                        ]
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_reviews("1", limit=10, exclude_spoilers=True)

    assert [r["reviewer"] for r in result["reviews"]] == ["bob"]
    assert result["returned"] == 1


def test_get_reviews_keeps_spoilers_by_default_and_flags_them(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [
                {"getReviews": _page([_review_edge("ann", 5, spoiler=True)])}
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    (review,) = server.get_reviews("1", limit=10)["reviews"]

    assert review["spoiler"] is True
    assert (review["reviewer"], review["rating"]) == ("ann", 5)
    assert review["text"] == "ann liked it."
    assert (review["likes"], review["comments"]) == (3, 5)
    assert review["date"] == "2023-11-14"
    assert review["url"] == "https://www.goodreads.com/review/ann"
    assert review["reviewer_url"] == "https://www.goodreads.com/user/show/ann"


def test_get_reviews_stops_mid_page_once_the_limit_is_reached(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_BY_LEGACY: [_reviews_book_response()],
            server._Q_REVIEWS: [
                {
                    "getReviews": _page(
                        [_review_edge("ann", 5), _review_edge("bob", 4)],
                        hasNextPage=True,
                        nextPageToken="page-2",
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_reviews("1", limit=1)

    assert [r["reviewer"] for r in result["reviews"]] == ["ann"]
    assert len(graphql.variables_for(server._Q_REVIEWS)) == 1


# ------------------------------------------------------------ similar_books


def test_similar_books_summarizes_book_nodes(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_SIMILAR: [
                {
                    "getSimilarBooks": _page(
                        [{"node": _book_node(2, "Another Book", 4.3)}],
                        hasNextPage=True,
                        nextPageToken="page-2",
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.similar_books("1-a-book", limit=1)

    (variables,) = graphql.variables_for(server._Q_SIMILAR)
    assert variables["id"] == "kca://book/1"
    assert result["book_id"] == "1"
    assert result["title"] == "A Book: Complete"
    assert result["returned"] == 1
    assert result["has_more"] is True
    assert result["similar"] == [
        {
            "book_id": "2",
            "title": "Another Book",
            "author": "Author 2",
            "average_rating": 4.3,
            "ratings_count": 20,
            "cover": "https://images.example/2.jpg",
            "url": "https://www.goodreads.com/book/show/2",
        }
    ]


def test_similar_books_rejects_a_negative_limit(monkeypatch):
    monkeypatch.setattr(server.gr, "graphql", _Graphql({}))

    with pytest.raises(ValueError, match="zero or greater"):
        server.similar_books("1", limit=-1)


# ------------------------------------------------------------- author_books


def test_author_books_reports_the_contributor_and_total(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_AUTHOR: [
                {
                    "getWorksByContributor": _page(
                        [{"node": _work_node(3, "Earlier Work", 3.9)}],
                        totalCount=42,
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.author_books("1", limit=1)

    (variables,) = graphql.variables_for(server._Q_AUTHOR)
    assert variables["input"] == {"id": "kca://author/9"}
    assert result["author"] == "An Author"
    assert result["author_url"] == "https://www.goodreads.com/author/show/9"
    assert result["total_works"] == 42
    assert result["returned"] == 1
    # 1 of 42 returned: more remain even though the page said hasNextPage=False.
    assert result["has_more"] is True
    assert result["works"] == [
        {
            "book_id": "3",
            "title": "Earlier Work",
            "author": "Author 3",
            "average_rating": 3.9,
            "ratings_count": 30,
            "cover": "https://images.example/3.jpg",
            "url": "https://www.goodreads.com/book/show/3",
        }
    ]


# ------------------------------------------------------------- series_books


def test_series_books_returns_reading_order_placements(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_SERIES: [
                {
                    "getWorksForSeries": _page(
                        [
                            {
                                "node": _work_node(4, "Prequel", 3.5),
                                "seriesPlacement": "0.5",
                                "isPrimary": False,
                            },
                            {
                                "node": _work_node(5, "Book One", 4.4),
                                "seriesPlacement": "1",
                                "isPrimary": True,
                            },
                        ]
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.series_books("1", limit=2)

    (variables,) = graphql.variables_for(server._Q_SERIES)
    assert variables["input"] == {"id": "kca://series/5"}
    # The input book is echoed like every other discovery tool does (#95).
    assert result["book_id"] == "1"
    assert result["title"] == "A Book: Complete"
    assert result["series"] == "Arc"
    assert result["series_index"] == 0
    assert result["returned"] == 2
    assert result["has_more"] is False
    assert [
        (b["title"], b["placement"], b["is_primary"], b["cover"], b["ratings_count"])
        for b in result["books"]
    ] == [
        ("Prequel", "0.5", False, "https://images.example/4.jpg", 40),
        ("Book One", "1", True, "https://images.example/5.jpg", 50),
    ]
    assert result["books"][1] == {
        "book_id": "5",
        "title": "Book One",
        "author": "Author 5",
        "average_rating": 4.4,
        "ratings_count": 50,
        "cover": "https://images.example/5.jpg",
        "url": "https://www.goodreads.com/book/show/5",
        "placement": "1",
        "is_primary": True,
    }
    assert set(result) == {
        "book_id",
        "title",
        "series",
        "series_index",
        "returned",
        "has_more",
        "books",
    }


def test_series_books_notes_a_standalone_without_a_second_call(monkeypatch):
    standalone = {
        "getBookByLegacyId": {
            "id": "kca://book/1",
            "legacyId": 1,
            "title": "A Standalone",
            "work": {"id": "kca://work/1"},
            "bookSeries": [],
        }
    }
    graphql = _Graphql({server._Q_BOOK_IDS: [standalone]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.series_books("1")

    assert result["book_id"] == "1"
    assert result["title"] == "A Standalone"
    assert result["series"] is None
    assert result["note"] == "This book isn't part of a Goodreads series."
    assert result["books"] == []
    assert result["returned"] == 0
    assert result["has_more"] is False
    assert len(graphql.calls) == 1
    # Both branches share the chainable keys; only this one adds `note`.
    assert set(result) == {
        "book_id",
        "title",
        "series",
        "note",
        "returned",
        "has_more",
        "books",
    }


# ------------------------------------------------------------- get_editions


def test_get_editions_flattens_the_edition_details(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_EDITIONS: [
                {
                    "getEditions": _page(
                        [
                            {
                                "node": {
                                    "legacyId": 11,
                                    "title": "A Book (Hardcover)",
                                    "imageUrl": "https://images.example/11.jpg",
                                    "webUrl": "https://www.goodreads.com/book/show/11",
                                    "details": {
                                        "format": "Hardcover",
                                        "publisher": "A Press",
                                        "publicationTime": 1600396415413,
                                        "isbn13": "9780000000001",
                                        "numPages": 320,
                                        "language": {"name": "English"},
                                    },
                                }
                            }
                        ],
                        totalCount=1,
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.get_editions("1", limit=1)

    (variables,) = graphql.variables_for(server._Q_EDITIONS)
    assert variables["id"] == "kca://work/1"
    assert result["book_id"] == "1"
    assert result["total_editions"] == 1
    assert result["returned"] == 1
    assert result["editions"] == [
        {
            "book_id": "11",
            "title": "A Book (Hardcover)",
            "cover": "https://images.example/11.jpg",
            "format": "Hardcover",
            "publisher": "A Press",
            "publication_time": 1600396415413,
            "publication_date": "2020-09-18",
            "isbn13": "9780000000001",
            "pages": 320,
            "language": "English",
            "url": "https://www.goodreads.com/book/show/11",
        }
    ]


def test_get_editions_tolerates_an_edition_without_details(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_EDITIONS: [
                {"getEditions": _page([{"node": {"legacyId": 12, "title": "Bare"}}])}
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    (edition,) = server.get_editions("1", limit=1)["editions"]

    assert edition["book_id"] == "12"
    assert edition["format"] is None
    assert edition["language"] is None
    assert edition["isbn13"] is None
    assert edition["publication_date"] is None


# ---------------------------------------------------------------- book_lists


def test_book_lists_summarizes_listopia_entries(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_BOOK_LISTS: [
                {
                    "getBookListsOfBook": _page(
                        [
                            {
                                "node": {
                                    "legacyId": 77,
                                    "title": "Best Dystopian Fiction",
                                    "userListVotesCount": 5000,
                                    "listBooksCount": 250,
                                    "webUrl": "https://www.goodreads.com/list/show/77",
                                }
                            }
                        ]
                    )
                }
            ],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.book_lists("1", limit=1)

    (variables,) = graphql.variables_for(server._Q_BOOK_LISTS)
    assert variables["id"] == "kca://book/1"
    assert result["book_id"] == "1"
    assert result["returned"] == 1
    assert result["lists"] == [
        {
            "list_id": 77,
            "title": "Best Dystopian Fiction",
            "votes": 5000,
            "books_count": 250,
            "url": "https://www.goodreads.com/list/show/77",
        }
    ]


def test_book_lists_skips_an_edge_with_no_node(monkeypatch):
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            server._Q_BOOK_LISTS: [{"getBookListsOfBook": _page([{"node": None}])}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.book_lists("1", limit=1)

    # An all-null entry would count toward limit and cite nothing.
    assert result["lists"] == []
    assert result["returned"] == 0


# ------------------------------------- discovery tools read past page one


def _list_node(legacy_id: int, title: str, _rating: float) -> dict[str, Any]:
    return {"legacyId": legacy_id, "title": title}


@pytest.mark.parametrize(
    ("tool", "query", "connection", "make_node", "key", "id_key"),
    [
        (server.author_books, "_Q_AUTHOR", "getWorksByContributor", _work_node, "works", "book_id"),
        (server.series_books, "_Q_SERIES", "getWorksForSeries", _work_node, "books", "book_id"),
        (server.get_editions, "_Q_EDITIONS", "getEditions", _list_node, "editions", "book_id"),
        (server.book_lists, "_Q_BOOK_LISTS", "getBookListsOfBook", _list_node, "lists", "list_id"),
    ],
    ids=["author_books", "series_books", "get_editions", "book_lists"],
)
def test_discovery_tools_follow_the_next_page_token(
    tool, query, connection, make_node, key, id_key, monkeypatch
):
    """Only similar_books and popular_books fetched a second page offline, so
    dropping `pageInfo`, `hasNextPage` or `nextPageToken` from these four
    queries stopped each tool at page one with every test still green."""
    first = _page(
        [{"node": make_node(21, "First", 4.0)}],
        hasNextPage=True,
        nextPageToken="page-2",
    )
    second = _page([{"node": make_node(22, "Second", 3.0)}])
    q = getattr(server, query)
    graphql = _Graphql(
        {
            server._Q_BOOK_IDS: [_BOOK_IDS_RESPONSE],
            q: [{connection: first}, {connection: second}],
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = tool("1", limit=5)

    calls = graphql.variables_for(q)
    assert [c["pagination"].get("after") for c in calls] == [None, "page-2"]
    assert [str(entry[id_key]) for entry in result[key]] == ["21", "22"]
    assert result["returned"] == 2
    # The second page said hasNextPage=False, so the connection is exhausted.
    assert result["has_more"] is False


# ------------------------------------------------------------ popular_books


def test_popular_books_asks_for_the_whole_year_by_default(monkeypatch):
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": _page([])}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=5)

    (variables,) = graphql.variables_for(server._Q_TOP_LIST)
    assert variables["name"] == "works-by-release-date-2024"
    # The all-time, worldwide chart. Goodreads' other values are other charts.
    assert variables["period"] == "A"
    assert variables["location"] == "ALL"
    assert variables["after"] is None
    assert variables["limit"] == server._POPULAR_PAGE_SIZE
    assert result == {
        "year": 2024,
        "month": None,
        "returned": 0,
        "has_more": False,
        "books": [],
    }


def test_popular_books_asks_for_a_single_month_when_given_one(monkeypatch):
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": _page([])}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, month=3, limit=5)

    (variables,) = graphql.variables_for(server._Q_TOP_LIST)
    assert variables["name"] == "books-by-release-date-2024-3"
    assert result["month"] == 3


@pytest.mark.parametrize("month", [0, 13, -1])
def test_popular_books_rejects_a_month_outside_the_calendar(month, monkeypatch):
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match="month must be between 1 and 12"):
        server.popular_books(2024, month=month)

    assert graphql.calls == []


@pytest.mark.parametrize("month", [1, 12])
def test_popular_books_accepts_the_edges_of_the_calendar(month, monkeypatch):
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": _page([])}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    assert server.popular_books(2024, month=month, limit=1)["month"] == month


@pytest.mark.parametrize("year", [25, 0, -1, 999, 10000])
def test_popular_books_rejects_a_year_that_is_not_four_digits(year, monkeypatch):
    """A nonsense year used to come back as an empty chart."""
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match="year must be a 4-digit release year"):
        server.popular_books(year)

    assert graphql.calls == []


@pytest.mark.parametrize("year", [1000, 9999])
def test_popular_books_accepts_the_edges_of_the_four_digit_range(year, monkeypatch):
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": _page([])}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    assert server.popular_books(year, limit=1)["year"] == year


def test_popular_books_does_not_call_another_failure_a_missing_chart(monkeypatch):
    def graphql(query, variables):
        raise GraphQLError([{"path": ["getTopList"], "errorType": "INTERNAL_ERROR"}])

    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(GraphQLError, match="INTERNAL_ERROR"):
        server.popular_books(2024)


def test_popular_books_rejects_a_negative_limit(monkeypatch):
    """A negative limit used to be read as 0 and answer an empty chart."""
    graphql = _Graphql({})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    with pytest.raises(ValueError, match="limit must be zero or greater"):
        server.popular_books(2024, limit=-1)

    assert graphql.calls == []


def test_popular_books_accepts_a_zero_limit(monkeypatch):
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": _page([])}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=0)

    assert (result["returned"], result["books"]) == (0, [])


def test_popular_books_carries_rank_and_count_onto_the_summary(monkeypatch):
    work = _work_node(6, "A Popular Work", 4.0)
    # The top list nests a Work's book under details.bestBook (see _Q_TOP_LIST).
    node = {"__typename": "Work", "stats": work["stats"], "details": {"bestBook": work["bestBook"]}}
    graphql = _Graphql(
        {
            server._Q_TOP_LIST: [
                {
                    "getTopList": _page(
                        [{"__typename": "TopListWorkEdge", "rank": 1, "count": 9001, "node": node}]
                    )
                }
            ]
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    (entry,) = server.popular_books(2024, limit=5)["books"]

    assert entry == {
        "rank": 1,
        "count": 9001,
        "book_id": "6",
        "title": "A Popular Work",
        "author": "Author 6",
        "average_rating": 4.0,
        "ratings_count": 60,
        "cover": "https://images.example/6.jpg",
        "url": "https://www.goodreads.com/book/show/6",
    }


def test_popular_books_reads_a_work_node_nested_under_details(monkeypatch):
    """The top-list shape puts the representative book at details.bestBook."""
    node = {
        "__typename": "Work",
        "details": {"bestBook": {"legacyId": 8, "title": "Nested Best Book"}},
        "stats": {"averageRating": 4.8},
    }
    graphql = _Graphql(
        {
            server._Q_TOP_LIST: [
                {
                    "getTopList": _page(
                        [{"__typename": "TopListWorkEdge", "rank": 2, "count": 5, "node": node}]
                    )
                }
            ]
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    (entry,) = server.popular_books(2024, limit=5)["books"]

    assert entry["book_id"] == "8"
    assert entry["title"] == "Nested Best Book"
    assert entry["average_rating"] == 4.8


def _top_list_book_edge(rank: int, count: int, node: dict[str, Any]) -> dict[str, Any]:
    """A chart entry for a Book, typed so the fake answers it with the
    `TopListBookEdge` fragment alone; untyped, it gets every fragment's fields."""
    return {
        "__typename": "TopListBookEdge",
        "rank": rank,
        "count": count,
        "node": {"__typename": "Book", **node},
    }


def test_popular_books_follows_the_next_page_token(monkeypatch):
    first = _page(
        [_top_list_book_edge(1, 3, _book_node(1, "One", 4.0))],
        hasNextPage=True,
        nextPageToken="page-2",
    )
    second = _page([_top_list_book_edge(2, 2, _book_node(2, "Two", 3.0))])
    graphql = _Graphql(
        {server._Q_TOP_LIST: [{"getTopList": first}, {"getTopList": second}]}
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=5)

    calls = graphql.variables_for(server._Q_TOP_LIST)
    assert [c["after"] for c in calls] == [None, "page-2"]
    assert [b["rank"] for b in result["books"]] == [1, 2]
    assert result["books"][0] == {
        "rank": 1,
        "count": 3,
        "book_id": "1",
        "title": "One",
        "author": "Author 1",
        "average_rating": 4.0,
        "ratings_count": 10,
        "cover": "https://images.example/1.jpg",
        "url": "https://www.goodreads.com/book/show/1",
    }
    assert result["returned"] == 2
    # The second page said hasNextPage=False, so the chart is exhausted.
    assert result["has_more"] is False
    assert set(result) == {"year", "month", "returned", "has_more", "books"}


def test_popular_books_reports_more_when_the_limit_lands_on_a_page_boundary(
    monkeypatch,
):
    """Stopped at `limit` with the page still promising a next page (#95)."""
    only = _page(
        [{"rank": 1, "count": 3, "node": _book_node(1, "One", 4.0)}],
        hasNextPage=True,
        nextPageToken="page-2",
    )
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": only}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=1)

    assert result["returned"] == 1
    assert result["has_more"] is True
    assert len(graphql.calls) == 1, "must not fetch a page it will discard"


def test_popular_books_reports_more_when_the_limit_stops_mid_page(monkeypatch):
    """Entries left unread on the page count as more, even with no next page."""
    only = _page(
        [
            {"rank": 1, "count": 3, "node": _book_node(1, "One", 4.0)},
            {"rank": 2, "count": 2, "node": _book_node(2, "Two", 3.0)},
        ]
    )
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": only}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=1)

    assert [b["rank"] for b in result["books"]] == [1]
    assert result["has_more"] is True


def test_popular_books_reports_no_more_when_the_page_ends_the_chart(monkeypatch):
    only = _page(
        [{"rank": 1, "count": 3, "node": _book_node(1, "One", 4.0)}],
        hasNextPage=False,
        nextPageToken="page-2",
    )
    graphql = _Graphql({server._Q_TOP_LIST: [{"getTopList": only}]})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=20)

    assert result["returned"] == 1
    assert result["has_more"] is False


def test_popular_books_caps_the_request_at_the_maximum(monkeypatch):
    def full_page(offset: int, **info: Any) -> dict[str, Any]:
        edges = [
            {"rank": offset + i, "count": 1, "node": _book_node(offset + i, "x", 4.0)}
            for i in range(server._POPULAR_PAGE_SIZE)
        ]
        return {"getTopList": _page(edges, **info)}

    graphql = _Graphql(
        {
            server._Q_TOP_LIST: [
                full_page(1, hasNextPage=True, nextPageToken="page-2"),
                full_page(31, hasNextPage=True, nextPageToken="page-3"),
            ]
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=999)

    assert result["returned"] == server._MAX_POPULAR
    # Stopped mid-page rather than draining a third page for entries to discard.
    assert len(graphql.variables_for(server._Q_TOP_LIST)) == 2
    # ...and says so: the cap, not the chart, ended the listing.
    assert result["has_more"] is True



def test_popular_books_reads_past_a_page_of_only_null_edges(monkeypatch):
    """A page of nulls is not the end of the chart (#267); it used to stop
    here and return nothing while saying `has_more`."""
    entry = {"rank": 1, "count": 1, "node": _book_node(1, "x", 4.0)}
    graphql = _Graphql(
        {
            server._Q_TOP_LIST: [
                {"getTopList": _page([None, {"rank": 0, "node": None}], hasNextPage=True, nextPageToken="page-2")},
                {"getTopList": _page([entry])},
            ]
        }
    )
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=5)

    assert [b["book_id"] for b in result["books"]] == ["1"]
    assert result["has_more"] is False


def test_popular_books_stops_at_its_page_cap(monkeypatch):
    """Pages that come back nearly empty used to cost up to `_MAX_POPULAR`
    requests; the walk now stops at `_MAX_POPULAR_PAGES` (#267)."""
    pages = [
        {"getTopList": _page([None], hasNextPage=True, nextPageToken=f"page-{i + 2}")}
        for i in range(server._MAX_POPULAR)
    ]
    graphql = _Graphql({server._Q_TOP_LIST: pages})
    monkeypatch.setattr(server.gr, "graphql", graphql)

    result = server.popular_books(2024, limit=server._MAX_POPULAR)

    assert len(graphql.variables_for(server._Q_TOP_LIST)) == server._MAX_POPULAR_PAGES
    assert result["returned"] == 0
    assert result["has_more"] is True

# ------------------------------------------------------------ compare_books


def _compared(book_id: str, rating: float | None, hist: dict[str, int] | None):
    return {
        "book_id": book_id,
        "title": f"Book {book_id}",
        "author": f"Author {book_id}",
        "average_rating": rating,
        "ratings_count": 100,
        "text_reviews_count": 10,
        "ratings_histogram": hist,
        "url": f"https://www.goodreads.com/book/show/{book_id}",
    }


def test_compare_books_ranks_by_rating_and_computes_polarization(monkeypatch):
    books = {
        "1": _compared("1", 3.0, {"1": 1, "2": 1, "3": 0, "4": 4, "5": 4}),
        "2": _compared("2", 4.5, {"1": 0, "2": 0, "3": 0, "4": 1, "5": 1}),
    }
    monkeypatch.setattr(server, "get_book", lambda bid: books[bid])

    result = server.compare_books(["1", "2"])

    assert result["compared"] == 2
    assert result["ranked_by"] == "average_rating (desc)"
    assert [b["book_id"] for b in result["books"]] == ["2", "1"]
    low, = [b for b in result["books"] if b["book_id"] == "1"]
    assert low["pct_positive"] == 80.0
    assert low["pct_critical"] == 20.0
    high, = [b for b in result["books"] if b["book_id"] == "2"]
    assert high["pct_positive"] == 100.0
    assert high["pct_critical"] == 0.0


def test_compare_books_carries_each_book_s_own_figures_over(monkeypatch):
    source = _compared("1", 3.0, {"1": 1, "2": 1, "3": 0, "4": 4, "5": 4})
    monkeypatch.setattr(server, "get_book", lambda bid: source)

    (book,) = server.compare_books(["1"])["books"]

    assert book == {**source, "pct_positive": 80.0, "pct_critical": 20.0}


def test_compare_books_reports_no_percentages_without_a_histogram(monkeypatch):
    monkeypatch.setattr(server, "get_book", lambda bid: _compared(bid, 4.0, None))

    (book,) = server.compare_books(["1"])["books"]

    assert book["ratings_histogram"] is None
    assert book["pct_positive"] is None
    assert book["pct_critical"] is None


def test_compare_books_puts_unrated_then_failed_books_last(monkeypatch):
    def fake_get_book(bid: str) -> dict[str, Any]:
        if bid == "3":
            raise ValueError(f"No book found for id {bid!r}.")
        return _compared(bid, None if bid == "2" else 4.0, None)

    monkeypatch.setattr(server, "get_book", fake_get_book)

    result = server.compare_books(["1", "2", "3"])

    assert result["compared"] == 2  # the failed id is not counted as compared
    assert [b.get("book_id") for b in result["books"]] == ["1", "2", "3"]
    assert result["books"][-1]["error"] == "No book found for id '3'."


def test_compare_books_compares_exactly_the_maximum_number_of_ids(monkeypatch):
    fetched: list[str] = []

    def fake_get_book(bid: str) -> dict[str, Any]:
        fetched.append(bid)
        return _compared(bid, 4.0, None)

    monkeypatch.setattr(server, "get_book", fake_get_book)

    ids = [str(i) for i in range(1, server._MAX_COMPARE + 1)]
    result = server.compare_books(ids)

    assert fetched == ids
    assert result["compared"] == server._MAX_COMPARE


def test_compare_books_refuses_more_ids_than_the_fan_out_cap(monkeypatch):
    """Trimming to the cap used to drop the extras without a word, and
    ``compared`` counted only the survivors. Now the call is refused before
    any book is fetched, and the message says how many were passed."""
    fetched: list[str] = []

    def fake_get_book(bid: str) -> dict[str, Any]:
        fetched.append(bid)
        return _compared(bid, 4.0, None)

    monkeypatch.setattr(server, "get_book", fake_get_book)

    ids = [str(i) for i in range(1, server._MAX_COMPARE + 4)]
    with pytest.raises(ValueError, match=r"at most 10 book ids; got 13"):
        server.compare_books(ids)

    assert fetched == []


def test_compare_books_fetches_a_repeated_id_once(monkeypatch):
    """A repeated id cost one page fetch per occurrence (#360)."""
    fetched: list[str] = []

    def fake_get_book(bid: str) -> dict[str, Any]:
        fetched.append(bid)
        return _compared(bid, 4.0, None)

    monkeypatch.setattr(server, "get_book", fake_get_book)

    result = server.compare_books(["2", "1", "2", "1", "2"])

    assert fetched == ["2", "1"]
    assert result["compared"] == 2
    assert [b["book_id"] for b in result["books"]] == ["2", "1"]


def test_compare_books_caps_distinct_ids_not_occurrences(monkeypatch):
    monkeypatch.setattr(server, "get_book", lambda bid: _compared(bid, 4.0, None))

    ids = [str(i) for i in range(1, server._MAX_COMPARE + 1)]
    result = server.compare_books(ids + ids)

    assert result["compared"] == server._MAX_COMPARE


def test_compare_books_docstring_allows_a_single_id():
    """The docstring said 2-10 while one id was accepted (#360)."""
    doc = server.compare_books.__doc__ or ""
    assert "2-10" not in doc
    assert "one id" in doc


# ---------------------------------------------------------------- get_shelf


def test_get_shelf_requests_the_rss_feed_and_returns_its_parse(monkeypatch):
    parsed = [{"title": "A Book", "link": "https://www.goodreads.com/book/show/1"}]
    get = _Get(_Response(text="<rss/>"))
    monkeypatch.setattr(server.gr, "get", get)
    monkeypatch.setattr(server.gr, "parse_shelf_rss", lambda text: ("to-read", parsed))
    monkeypatch.setattr(server, "DEFAULT_USER_ID", "111")

    result = server.get_shelf()

    assert get.calls == [("/review/list_rss/111", {"shelf": "to-read", "page": 1})]
    assert result is parsed


def test_get_shelf_passes_the_requested_shelf_user_and_page(monkeypatch):
    get = _Get(_Response(text="<rss/>"))
    monkeypatch.setattr(server.gr, "get", get)
    monkeypatch.setattr(server.gr, "parse_shelf_rss", lambda text: ("read", []))

    server.get_shelf(shelf="read", user_id="222", page=3)

    assert get.calls == [("/review/list_rss/222", {"shelf": "read", "page": 3})]


@pytest.mark.parametrize("page", [0, -1])
def test_get_shelf_rejects_a_page_below_one(page, monkeypatch):
    """page=0 or a negative page went straight into the RSS URL."""
    get = _Get(_Response(text="<rss/>"))
    monkeypatch.setattr(server.gr, "get", get)
    monkeypatch.setattr(server.gr, "parse_shelf_rss", lambda text: ("to-read", []))

    with pytest.raises(ValueError, match="page must be 1 or greater"):
        server.get_shelf(user_id="222", page=page)

    assert get.calls == []


def test_get_shelf_parses_the_body_of_the_response_it_fetched(monkeypatch):
    """Guard against parsing a stale/empty string instead of the fetched feed."""
    seen: list[str] = []
    monkeypatch.setattr(server.gr, "get", _Get(_Response(text="<rss>feed</rss>")))
    monkeypatch.setattr(
        server.gr, "parse_shelf_rss", lambda text: seen.append(text) or ("to-read", [])
    )

    server.get_shelf(user_id="222")

    assert seen == ["<rss>feed</rss>"]


# ------------------------------------------- client state every tool leans on


def test_client_builds_its_transport_once_and_points_it_at_goodreads():
    """Every tool goes through this property; a per-call client would drop
    connection reuse and the shared headers silently."""
    client = GoodreadsClient()
    assert client._client is None

    transport = client.client
    try:
        assert str(transport.base_url) == BASE
        # Without these httpx introduces itself as "python-httpx" and accepts
        # anything, which is not how a browser asks for a page.
        assert transport.headers["User-Agent"].startswith("Mozilla/5.0 ")
        assert transport.headers["Accept"].startswith("text/html,")
        assert transport.headers["Accept-Language"] == "en-US,en;q=0.9"
        # A second access must hand back the same client, not a fresh one.
        assert client.client is transport
    finally:
        transport.close()


def test_graphql_config_is_discovered_once_and_then_cached():
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.startswith("/_next/"):
            return httpx.Response(
                200,
                text=(
                    '{"Prod":{"appsync":{"apiKey":"da2-legacykey00000000000000",'
                    '"endpoint":"https://kxbwmqov6jgg3daaamb744ycu4.appsync-api.'
                    'us-east-1.amazonaws.com/graphql","region":"us-east-1"},'
                    '"shortName":"Prod"}}'
                ),
            )
        return httpx.Response(
            200,
            text='<script src="/_next/static/chunks/pages/_app-deadbeef.js"></script>',
        )

    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url=BASE, transport=httpx.MockTransport(handler)
    )
    try:
        first = client.graphql_config()
        after_discovery = list(requests)
        second = client.graphql_config()

        assert second == first
        # The cache hit must not re-fetch the page or the bundle.
        assert requests == after_discovery
        # force=True is the escape hatch when the cached pair stops working.
        assert client.graphql_config(force=True) == first
        assert requests == after_discovery + after_discovery
    finally:
        client._client.close()
