"""The live suite's expected failures for the GraphQL block (#499).

The owner approved a short list of live tests, those with no page route, to
count `GraphQLBlocked` as an expected failure:
https://github.com/Danathar/goodreads-mcp/issues/499#issuecomment-7523584619

The live suite skips offline, so these tests read its marks and run the two
bodies that judge a shortened answer against stand-in results.
"""

from __future__ import annotations

import importlib
from typing import Any

import pytest

from goodreads_mcp import server
from goodreads_mcp.client import GraphQLBlocked, WAFChallenge

live = importlib.import_module("tests.e2e.test_smoke_live")

_APPROVED = {
    "test_graphql_config_resolves_live",
    "test_get_reviews_paginates_past_30_live",
    "test_get_reviews_rating_filters_live",
    "test_get_reviews_sort_language_and_search_live",
    "test_popular_books_month_paginates_live",
}

# The page-route tests the owner approved to count `WAFChallenge` alone as an
# expected failure, because Goodreads challenges those pages intermittently
# (#548): https://github.com/Danathar/goodreads-mcp/issues/548
# They expect `PageChallenged`, which their wrapper raises for a page challenge
# but never for `GraphQLBlocked`, a `WAFChallenge` subclass.
_APPROVED_WAF = {
    "test_author_books_live",
    "test_get_editions_live",
    "test_list_shelves_live",
}


def test_only_the_approved_live_tests_accept_the_graphql_block():
    marked = set()
    waf_marked = set()
    for name, test in vars(live).items():
        if not name.startswith("test_"):
            continue
        for mark in getattr(test, "pytestmark", []):
            if mark.name != "xfail":
                continue
            # No xfail may be wider than named errors (#421, #499, #548).
            raises = mark.kwargs["raises"]
            errors = set(raises) if isinstance(raises, tuple) else {raises}
            assert errors <= {
                GraphQLBlocked,
                server.ShelfFeedUnavailable,
                live.PageChallenged,
            }, name
            assert mark.kwargs["strict"] is False
            # pytest matches `raises` with isinstance: list every test whose
            # xfail would excuse a GraphQL block, not only those naming it.
            if any(issubclass(GraphQLBlocked, error) for error in errors):
                marked.add(name)
            if live.PageChallenged in errors:
                waf_marked.add(name)
    assert marked == _APPROVED
    assert waf_marked == _APPROVED_WAF


@pytest.mark.parametrize("name", sorted(_APPROVED_WAF))
def test_a_page_challenge_is_expected_but_a_graphql_block_is_not(monkeypatch, name):
    """#548 excuses a page challenge only. A GraphQL block from a page-route
    test means its fallback (#499) broke, so it must fail the test, not xfail."""
    test = getattr(live, name)

    def raise_(error: Exception) -> None:
        monkeypatch.setattr(live, "server", _Raising(error))
        test()

    with pytest.raises(live.PageChallenged) as caught:
        raise_(WAFChallenge("challenged"))
    assert type(caught.value.__cause__) is WAFChallenge
    with pytest.raises(GraphQLBlocked):
        raise_(GraphQLBlocked("blocked"))
    with pytest.raises(ValueError):
        raise_(ValueError("parse"))


class _Raising:
    """A stand-in for `server` whose every tool raises `error`."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def __getattr__(self, attr: str) -> Any:
        def tool(*args: Any, **kwargs: Any) -> Any:
            raise self._error

        return tool


def _reviews(count: int, **extra: Any) -> dict[str, Any]:
    return {"returned": count, "has_more": True, "reviews": [{}] * count, **extra}


def _chart(count: int, **extra: Any) -> dict[str, Any]:
    books = [
        {"rank": rank, "title": "t", "url": "u"} for rank in range(1, count + 1)
    ]
    return {"returned": count, "has_more": True, "books": books, **extra}


_CASES = [
    (
        "get_reviews",
        live.test_get_reviews_paginates_past_30_live,
        _reviews,
        server._REVIEWS_BLOCKED_NOTE,
        45,
        30,
    ),
    (
        "popular_books",
        live.test_popular_books_month_paginates_live,
        _chart,
        server._CHART_BLOCKED_NOTE,
        35,
        15,
    ),
]


@pytest.mark.parametrize("tool, body, result, note, full, first_page", _CASES)
def test_a_shortened_answer_is_expected_only_when_it_is_the_blocked_one(
    monkeypatch, tool, body, result, note, full, first_page
):
    def run(answer: dict[str, Any]) -> None:
        monkeypatch.setattr(server, tool, lambda *args, **kwargs: answer)
        body()

    run(result(full))
    # A later page answered after the first was blocked: nothing to excuse.
    run(result(full, note=note))
    with pytest.raises(GraphQLBlocked):
        run(result(first_page, note=note))

    for wrong in (
        result(first_page),  # short with no word of a block
        result(first_page, note="something else"),
        result(5, note=note),  # less than the first page holds
        {**result(first_page, note=note), "has_more": False},
    ):
        with pytest.raises(AssertionError):
            run(wrong)
