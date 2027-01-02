"""Offline tests for tool behavior around pagination and rich book data."""

from __future__ import annotations

from typing import Any

import pytest

from goodreads_mcp import server


def test_paginated_graphql_edges_follows_tokens(monkeypatch):
    calls: list[dict[str, Any]] = []
    pages = [
        {
            "totalCount": 4,
            "edges": [{"node": {"legacyId": 1}}, {"node": {"legacyId": 2}}],
            "pageInfo": {"hasNextPage": True, "nextPageToken": "page-2"},
        },
        {
            "totalCount": 4,
            "edges": [{"node": {"legacyId": 3}}, {"node": {"legacyId": 4}}],
            "pageInfo": {"hasNextPage": False, "nextPageToken": None},
        },
    ]

    def graphql(query, variables):
        calls.append(variables)
        return {"connection": pages[len(calls) - 1]}

    monkeypatch.setattr(server.gr, "graphql", graphql)
    edges, has_more, total, cut_short = server._paginated_graphql_edges(
        "query", "connection", {"id": "book"}, 4
    )

    assert [edge["node"]["legacyId"] for edge in edges] == [1, 2, 3, 4]
    assert calls[0]["pagination"] == {"limit": 20}
    assert calls[1]["pagination"] == {"limit": 20, "after": "page-2"}
    assert has_more is False
    assert total == 4
    assert cut_short is False


def test_paginated_graphql_edges_reports_more_when_limit_reached(monkeypatch):
    def graphql(query, variables):
        return {
            "connection": {
                "edges": [{"node": {"legacyId": 1}}],
                "pageInfo": {"hasNextPage": True, "nextPageToken": "next"},
            }
        }

    monkeypatch.setattr(server.gr, "graphql", graphql)
    edges, has_more, total, _ = server._paginated_graphql_edges(
        "query", "connection", {}, 1
    )

    assert len(edges) == 1
    assert has_more is True
    assert total is None


def test_paginated_graphql_edges_uses_bounded_page_sizes(monkeypatch):
    calls: list[dict[str, Any]] = []

    def graphql(query, variables):
        calls.append(variables)
        page_size = variables["pagination"]["limit"]
        return {
            "connection": {
                "edges": [{"node": {"legacyId": i}} for i in range(page_size)],
                "pageInfo": {
                    "hasNextPage": len(calls) == 1,
                    "nextPageToken": "page-2" if len(calls) == 1 else None,
                },
            }
        }

    monkeypatch.setattr(server.gr, "graphql", graphql)
    edges, has_more, _, _ = server._paginated_graphql_edges("query", "connection", {}, 35)

    assert len(edges) == 35
    assert [call["pagination"]["limit"] for call in calls] == [20, 20]
    assert calls[1]["pagination"]["after"] == "page-2"
    # The second page overshoots the limit by five edges.
    assert has_more is True


@pytest.mark.parametrize("limit", [5, 20, 25, 39, 40, 41])
def test_paginated_graphql_edges_walks_page_number_cursors(monkeypatch, limit):
    """Model the real server: the cursor names a page number and the offset
    is (page - 1) * limit, using the limit sent with that request. Any walk
    that varies the page size returns duplicates and skips items."""
    import base64
    import json

    ids = list(range(1000, 1060))

    def token(page):
        return base64.b64encode(json.dumps({"next_page": page}).encode()).decode()

    def graphql(query, variables):
        pagination = variables["pagination"]
        page_size = pagination["limit"]
        after = pagination.get("after")
        page = json.loads(base64.b64decode(after))["next_page"] if after else 1
        start = (page - 1) * page_size
        chunk = ids[start : start + page_size]
        more = start + page_size < len(ids)
        return {
            "connection": {
                "totalCount": len(ids),
                "edges": [{"node": {"legacyId": i}} for i in chunk],
                "pageInfo": {
                    "hasNextPage": more,
                    "nextPageToken": token(page + 1) if more else None,
                },
            }
        }

    monkeypatch.setattr(server.gr, "graphql", graphql)
    edges, has_more, total, _ = server._paginated_graphql_edges(
        "query", "connection", {}, limit
    )

    assert [edge["node"]["legacyId"] for edge in edges] == ids[:limit]
    assert has_more is True
    assert total == len(ids)


def test_paginated_graphql_edges_rejects_negative_limit():
    with pytest.raises(ValueError, match="zero or greater"):
        server._paginated_graphql_edges("query", "connection", {}, -1)


def test_get_book_exposes_all_series_and_richer_fields(monkeypatch):
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "A Book",
            "titleComplete": "A Book: Complete",
            "imageUrl": "https://images.example/cover.jpg",
            "description": "<p>A description.</p>",
            "primaryContributorEdge": {"node": {"name": "An Author"}},
            "work": {
                "stats": {
                    "averageRating": 4.1,
                    "ratingsCount": 10,
                    "ratingsCountDist": [1, 1, 2, 3, 3],
                    "textReviewsCount": 3,
                    "textReviewsLanguageCounts": [
                        {"isoLanguageCode": "spa", "count": 2},
                        {"isoLanguageCode": "eng", "count": 10},
                        {"isoLanguageCode": "fra", "count": 1},
                    ],
                }
            },
            "details": {"publicationTime": 1600396415413},
            "bookSeries": [
                {"userPosition": "1", "series": {"title": "Main Series"}},
                {"userPosition": "2", "series": {"title": "Shared World"}},
            ],
        }
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1", review_language_limit=2)

    assert book["cover"] == "https://images.example/cover.jpg"
    assert book["publication_date"] == "2020-09-18"
    assert book["series"] == "Main Series"
    assert book["series_memberships"] == [
        {"series": "Main Series", "position": "1"},
        {"series": "Shared World", "position": "2"},
    ]
    assert book["review_languages"] == {"eng": 10, "spa": 2}


def test_get_book_copies_each_edition_and_review_figure_under_its_own_name(monkeypatch):
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "A Book",
            "titleComplete": "A Book: Complete",
            "work": {"stats": {"ratingsCount": 10, "textReviewsCount": 3}},
            "details": {
                "numPages": 374,
                "format": "Hardcover",
                "publisher": "A Press",
                "publicationTime": 1600396415413,
            },
            "bookSeries": [
                {"userPosition": "1", "series": {"title": "Main Series"}},
                {"userPosition": "7", "series": {"title": "Shared World"}},
            ],
        }
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    book = server.get_book("1")

    wanted = {
        "title": "A Book: Complete",
        "text_reviews_count": 3,
        "pages": 374,
        "format": "Hardcover",
        "publisher": "A Press",
        "publication_time": 1600396415413,
        # The position belongs to the series named in "series", the first one.
        "series": "Main Series",
        "series_position": "1",
    }
    assert {name: book.get(name) for name in wanted} == wanted


def test_get_book_without_a_root_field_skips_titled_entries_that_are_not_books(
    monkeypatch,
):
    apollo = {
        "Series:5": {"title": "A Series", "webUrl": "https://example.test/series/5"},
        "Book:1": {"legacyId": 1, "title": "A Book"},
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    assert server.get_book("1")["title"] == "A Book"


def test_get_book_skips_a_genre_edge_whose_genre_is_null(monkeypatch):
    apollo = {
        "Book:1": {
            "legacyId": 1,
            "title": "A Book",
            "bookGenres": [{"genre": None}, {"genre": {"name": "Fantasy"}}],
        }
    }
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    assert server.get_book("1")["genres"] == ["Fantasy"]


def test_book_ids_tolerates_a_membership_whose_series_is_null():
    ids = server._book_ids({"legacyId": 1, "bookSeries": [{"series": None}]})

    assert ids["series_memberships"] == [{"id": None, "title": None, "url": None}]


@pytest.mark.parametrize("connection", [None, {"edges": None}])
def test_paginated_graphql_edges_reads_a_null_connection_as_empty(
    monkeypatch, connection
):
    monkeypatch.setattr(
        server.gr, "graphql", lambda query, variables: {"connection": connection}
    )

    edges, has_more, total, cut_short = server._paginated_graphql_edges(
        "query", "connection", {}, 5
    )

    assert (edges, has_more, total, cut_short) == ([], False, None, False)


def test_get_book_rejects_negative_language_limit(monkeypatch):
    apollo = {"Book:1": {"legacyId": 1, "title": "A Book"}}
    monkeypatch.setattr(server, "_fetch_book_apollo", lambda book_id: apollo)

    with pytest.raises(ValueError, match="zero or greater"):
        server.get_book("1", review_language_limit=-1)


def test_series_books_can_select_a_secondary_series(monkeypatch):
    resolved = {
        "legacy_id": 1,
        "title": "A Book",
        "series_memberships": [
            {"id": "series-1", "title": "Main Series"},
            {"id": "series-2", "title": "Shared World"},
        ],
    }
    captured: dict[str, Any] = {}

    def paginate(query, connection_name, variables, limit):
        captured.update(variables)
        return [], False, None, False

    monkeypatch.setattr(server, "_resolve_book_ids", lambda book_id: resolved)
    monkeypatch.setattr(server, "_paginated_graphql_edges", paginate)

    result = server.series_books("1", series_index=1)

    assert captured["input"] == {"id": "series-2"}
    assert result["series"] == "Shared World"
    assert result["series_index"] == 1


def test_series_books_rejects_unknown_series_index(monkeypatch):
    resolved = {
        "legacy_id": 1,
        "title": "A Book",
        "series_memberships": [
            {"id": "series-1", "title": "Main Series"}
        ],
    }
    monkeypatch.setattr(server, "_resolve_book_ids", lambda book_id: resolved)

    with pytest.raises(ValueError, match="out of range"):
        server.series_books("1", series_index=1)
