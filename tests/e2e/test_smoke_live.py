"""Opt-in live smoke tests against real Goodreads endpoints.

These hit the network and can break when Goodreads changes its markup or
WAF posture — exactly the failures worth catching. They're skipped unless
GOODREADS_LIVE=1 so the default test run stays offline and deterministic.

    GOODREADS_LIVE=1 pytest tests/e2e/test_smoke_live.py -v
"""

from __future__ import annotations

import functools
import os

import pytest

from goodreads_mcp import client as client_mod
from goodreads_mcp import server
from goodreads_mcp.client import GoodreadsClient, GraphQLBlocked, WAFChallenge

pytestmark = pytest.mark.skipif(
    os.environ.get("GOODREADS_LIVE") != "1",
    reason="set GOODREADS_LIVE=1 to run live network smoke tests",
)

# #499: since Dec 2026 Goodreads challenges GraphQL POSTs, and a few cases have
# no page route. The owner approved these, and only these, as expected failures:
# https://github.com/Danathar/goodreads-mcp/issues/499#issuecomment-7523584619
# Not strict: they run and assert as usual whenever GraphQL answers. `raises`
# keeps every other failure real. Adding a test here needs an owner decision.
_NO_ROUTE_WHILE_BLOCKED = pytest.mark.xfail(
    raises=GraphQLBlocked,
    strict=False,
    reason="GraphQL is challenged and this case has no page route: "
    "https://github.com/Danathar/goodreads-mcp/issues/499",
)

# #548: Goodreads also answers some Rails pages with the WAF challenge, and the
# challenge is intermittent. The owner approved marking these three page-route
# tests as expected failures on `WAFChallenge` alone (option A):
# https://github.com/Danathar/goodreads-mcp/issues/548
# Not strict: they run and assert as usual whenever the page answers. Adding a
# test here needs an owner decision.
#
# `GraphQLBlocked` subclasses `WAFChallenge`, and pytest matches `raises` with
# isinstance, so `raises=WAFChallenge` would also pass off a GraphQL block as
# expected: a page route that stopped catching the block (#499) would read as
# an xfail. `_page_challenged` turns a page challenge into `PageChallenged`,
# which is not a `WAFChallenge`, and lets `GraphQLBlocked` through untouched,
# so only `PageChallenged` is expected and every other failure stays real.


class PageChallenged(Exception):
    """A `WAFChallenge` from a page request, never a `GraphQLBlocked`."""


def _page_challenged(test):
    @functools.wraps(test)
    def run():
        try:
            test()
        except GraphQLBlocked:
            raise
        except WAFChallenge as e:
            raise PageChallenged(str(e)) from e

    return run


_PAGE_CHALLENGED = pytest.mark.xfail(
    raises=PageChallenged,
    strict=False,
    reason="Goodreads challenges this page with the WAF intermittently: "
    "https://github.com/Danathar/goodreads-mcp/issues/548",
)


def test_search_books_live():
    results = server.search_books("project hail mary", max_results=3)
    assert results, "autocomplete returned nothing"
    top = results[0]
    assert top["book_id"]
    assert top["title"]


def test_get_book_live_bypasses_waf():
    """Regression guard: the plain book page is WAF-gated; .xml must work."""
    book = server.get_book("54493401")
    assert book["title"] == "Project Hail Mary"
    assert book["author"]
    assert book["genres"]


def test_get_book_first_published_and_identifiers_live():
    """A 2001 paperback of a 1951 novel: edition date and first publication differ."""
    book = server.get_book("5107")  # The Catcher in the Rye
    assert book["publication_date"] > book["first_published"]
    assert book["first_published"].startswith("1951")
    assert book["original_title"] == "The Catcher in the Rye"
    assert book["language"] == "English"
    assert book["isbn"] and book["asin"]
    assert book["author_url"].startswith("https://www.goodreads.com/author/show/")


def test_get_book_accepts_slug_form_live():
    book = server.get_book("11870085-the-fault-in-our-stars")
    assert book["book_id"] == "11870085"


def test_get_book_histogram_and_languages_live():
    book = server.get_book("54493401")
    hist = book["ratings_histogram"]
    assert set(hist) == {"1", "2", "3", "4", "5"}
    assert all(isinstance(v, int) for v in hist.values())
    # most books skew positive: 5-star count should dominate 1-star
    assert hist["5"] > hist["1"]
    assert book["text_reviews_count"]
    assert book["review_languages"]


def test_get_book_series_position_live():
    book = server.get_book("2767052")  # The Hunger Games, book 1
    assert book["series"]
    assert book["series_position"] == "1"
    assert book["series_memberships"][0] == {
        "series": "The Hunger Games",
        "position": "1",
    }
    assert book["cover"].startswith("https://")
    assert book["publication_date"]


@_NO_ROUTE_WHILE_BLOCKED
def test_graphql_config_resolves_live(monkeypatch):
    client = GoodreadsClient()
    endpoint, key = client.graphql_config(force=True)
    assert "appsync-api" in endpoint and endpoint.endswith("/graphql")
    assert key.startswith("da2-")
    # The fallback discovery page must resolve on its own too (#370): it is
    # only tried when the first page fails, so nothing else exercises it live.
    monkeypatch.setattr(
        client_mod, "CONFIG_DISCOVERY_PATHS", (client_mod.CONFIG_DISCOVERY_FALLBACK_PATH,)
    )
    assert client.graphql_config(force=True) == (endpoint, key)
    data = client.graphql(
        "query($id: Int!){ getBookByLegacyId(legacyId:$id){ legacyId } }",
        {"id": 54493401},
    )
    assert data["getBookByLegacyId"]["legacyId"] == 54493401


def test_get_reviews_live():
    res = server.get_reviews("54493401", limit=5)
    assert res["returned"] == 5
    assert res["total_text_reviews"] and res["total_text_reviews"] > 1000
    for r in res["reviews"]:
        assert r["reviewer"]
        assert 1 <= r["rating"] <= 5
        assert r["text"] and "<" not in r["text"]  # prose, HTML stripped
    # citation links (most reviews have one; deleted sub-resources -> null)
    urls = [r["url"] for r in res["reviews"] if r["url"]]
    assert urls
    assert all(u.startswith("https://www.goodreads.com/review/show/") for u in urls)


def test_book_page_lists_reviews_live():
    """The book page route itself, whether or not GraphQL answers today:
    `get_reviews` reads it when GraphQL is challenged (#499)."""
    conn = server._book_page_review_connection(server._fetch_book_apollo("54493401"))
    assert conn["totalCount"] > 1000
    nodes = [e["node"] for e in conn["edges"]]
    assert len(nodes) >= 5
    assert all(n["creator"] and n["text"] for n in nodes)
    assert any(n["rating"] for n in nodes)


@_NO_ROUTE_WHILE_BLOCKED
def test_get_reviews_paginates_past_30_live():
    """The whole point of the GraphQL backbone: more than one page.

    While GraphQL is challenged the tool does not raise here: it returns the
    first page with its blocked note (#499). That answer is checked, then
    raised as GraphQLBlocked so the mark records it as expected.
    """
    res = server.get_reviews("54493401", limit=45)
    if res.get("note") == server._REVIEWS_BLOCKED_NOTE and res["returned"] < 45:
        assert res["returned"] == len(res["reviews"]) == server._REVIEW_PAGE_SIZE
        assert res["has_more"] is True
        raise GraphQLBlocked(res["note"])
    assert res["returned"] == 45


@_NO_ROUTE_WHILE_BLOCKED
def test_get_reviews_rating_filters_live():
    # positive
    pos = server.get_reviews(
        "2767052", limit=20, min_rating=5, exclude_spoilers=True
    )
    assert all(r["rating"] == 5 for r in pos["reviews"])
    assert all(r["spoiler"] is False for r in pos["reviews"])
    # critical
    crit = server.get_reviews("54493401", limit=8, max_rating=2)
    assert crit["reviews"]
    assert all(r["rating"] <= 2 for r in crit["reviews"])


@_NO_ROUTE_WHILE_BLOCKED
def test_get_reviews_sort_language_and_search_live():
    newest = server.get_reviews("54493401", limit=5, sort="newest")
    oldest = server.get_reviews("54493401", limit=5, sort="oldest")
    assert newest["reviews"] and oldest["reviews"]
    assert oldest["reviews"][0]["date"] < newest["reviews"][-1]["date"]
    dates = [r["date"] for r in newest["reviews"]]
    assert dates == sorted(dates, reverse=True)
    # Filters apply server-side, so the total shrinks to the matching reviews.
    every = server.get_reviews("54493401", limit=1)["total_text_reviews"]
    spanish = server.get_reviews("54493401", limit=3, language="es")
    assert spanish["reviews"] and 0 < spanish["total_text_reviews"] < every
    found = server.get_reviews("54493401", limit=3, search="astrophage")
    assert found["reviews"] and 0 < found["total_text_reviews"] < every


# --------------------------------------------------- discovery (Tier 2/3)


def test_similar_books_live():
    res = server.similar_books("2767052", limit=5)
    assert len(res["similar"]) == 5
    b = res["similar"][0]
    assert b["book_id"] and b["title"] and b["author"]
    assert b["cover"].startswith("https://")
    assert b["url"].startswith("https://www.goodreads.com/book/show/")


def test_similar_page_lists_similar_books_live():
    """The similar-books page route itself, whether or not GraphQL answers
    today: `similar_books` reads it when GraphQL is challenged (#505)."""
    books, _ = server._similar_page_books({"work_legacy_id": "2792775"}, 100)
    assert len(books) >= 5
    assert "2767052" not in [b["book_id"] for b in books]  # the book itself
    assert all(b["book_id"] and b["title"] and b["author"] for b in books)
    assert all(b["cover"].startswith("https://") for b in books)
    assert all(
        b["url"].startswith("https://www.goodreads.com/book/show/") for b in books
    )


@_PAGE_CHALLENGED
@_page_challenged
def test_author_books_live():
    res = server.author_books("2767052", limit=5)  # Suzanne Collins
    assert res["author"] == "Suzanne Collins"
    assert res["author_url"].startswith("https://www.goodreads.com/author/show/")
    assert res["total_works"] and res["total_works"] > 1
    titles = [w["title"] for w in res["works"]]
    assert "The Hunger Games" in titles
    if "note" in res:
        # GraphQL was challenged and the author's books page answered (#499, #505).
        assert res["note"] == server._AUTHOR_BLOCKED_NOTE
    # The author's books page route itself, whether or not GraphQL answers
    # today: `author_books` reads its markup when GraphQL is challenged (#505).
    works, has_more, total = server._author_page_works(
        {"contributor_url": "https://www.goodreads.com/author/show/153394.Suzanne_Collins"},
        5,
    )
    assert len(works) == 5
    assert has_more is True
    assert total and total > 5
    assert works[0]["book_id"] == "2767052"
    assert works[0]["title"] == "The Hunger Games"
    assert all(w["author"] == "Suzanne Collins" for w in works)
    assert all(isinstance(w["average_rating"], float) for w in works)
    assert all(isinstance(w["ratings_count"], int) for w in works)
    assert all(w["cover"].startswith("https://") for w in works)
    assert all(
        w["url"].startswith("https://www.goodreads.com/book/show/") for w in works
    )


def test_series_books_live():
    res = server.series_books("2767052", limit=10)
    assert res["series"] == "The Hunger Games"
    main = [b for b in res["books"] if b["placement"] == "1"]
    assert main and main[0]["title"] == "The Hunger Games"
    assert main[0]["book_id"] == "2767052"
    assert main[0]["url"].startswith("https://www.goodreads.com/book/show/2767052")
    if "note" in res:
        # GraphQL was challenged and the series page answered (#499, #505);
        # the page does not say which works are main-sequence.
        assert main[0]["is_primary"] is None
    else:
        # the main-sequence book 1 should be flagged primary
        assert main[0]["is_primary"] is True


def test_series_page_lists_the_series_live():
    """The series page route itself, whether or not GraphQL answers today:
    `series_books` reads it when GraphQL is challenged (#505)."""
    books, _ = server._series_page_books(
        {"url": "https://www.goodreads.com/series/73758-the-hunger-games"}, 100
    )
    placements = {b["placement"]: b for b in books}
    assert placements["1"]["book_id"] == "2767052"
    assert placements["2"]["title"] == "Catching Fire"
    assert all(b["book_id"] and b["url"] and b["author"] for b in books)


def test_series_books_standalone_returns_note_live():
    res = server.series_books("54493401")  # Project Hail Mary, standalone
    assert res["series"] is None
    assert res["books"] == []


@_PAGE_CHALLENGED
@_page_challenged
def test_get_editions_live():
    res = server.get_editions("2767052", limit=5)
    assert res["total_editions"] and res["total_editions"] > 1
    assert len(res["editions"]) == 5
    e = res["editions"][0]
    assert e["format"]
    assert e["url"].startswith("https://www.goodreads.com/book/show/")
    if "note" in res:
        # GraphQL was challenged and the editions page answered (#499, #505).
        assert res["note"] == server._EDITIONS_BLOCKED_NOTE
    # The editions page route itself, whether or not GraphQL answers today:
    # `get_editions` reads its markup when GraphQL is challenged (#505).
    editions, has_more, total = server._editions_page_editions(
        {"work_legacy_id": "2792775"}, 35
    )
    assert len(editions) == 35
    assert has_more is True
    assert total and total > 35
    assert "2767052" in [e["book_id"] for e in editions]
    assert all(e["book_id"] and e["title"] and e["format"] for e in editions)
    assert any(e["isbn13"] for e in editions)
    assert any(e["publication_date"] for e in editions)
    assert all(e["cover"].startswith("https://") for e in editions)
    assert all(
        e["url"].startswith("https://www.goodreads.com/book/show/") for e in editions
    )


def test_get_editions_paginates_past_30_live():
    res = server.get_editions("2767052", limit=35)
    assert res["returned"] == 35
    assert res["total_editions"] >= 35
    assert res["has_more"] is True
    assert all(e["book_id"] and e["url"] for e in res["editions"])


def test_book_lists_live():
    res = server.book_lists("2767052", limit=5)
    assert res["lists"]
    lst = res["lists"][0]
    assert lst["title"]
    assert isinstance(lst["votes"], int) and lst["votes"] > 0
    assert lst["url"].startswith("https://www.goodreads.com/list/show/")


def test_lists_page_lists_the_books_lists_live():
    """The lists page route itself, whether or not GraphQL answers today:
    `book_lists` reads its markup when GraphQL is challenged (#505)."""
    lists, has_more = server._lists_page_lists({"legacy_id": 2767052}, 100)
    assert len(lists) >= 5
    assert has_more is True
    assert all(item["list_id"] and item["title"] for item in lists)
    assert all(item["votes"] and item["books_count"] for item in lists)
    assert all(
        item["url"].startswith("https://www.goodreads.com/list/show/") for item in lists
    )


def test_popular_books_year_live():
    res = server.popular_books(2025, limit=5)  # whole year (Work nodes)
    assert res["returned"] == 5
    b = res["books"][0]
    assert b["rank"] == 1
    assert b["title"] and b["author"]
    assert isinstance(b["count"], int) and b["count"] > 0
    assert b["url"].startswith("https://www.goodreads.com/book/show/")


def test_chart_page_lists_popular_books_live():
    """The chart page route itself, whether or not GraphQL answers today:
    `popular_books` reads it when GraphQL is challenged (#499)."""
    edges = server._chart_page_top_list(2025, None)["edges"]
    assert len(edges) >= 10
    assert [e["rank"] for e in edges[:3]] == [1, 2, 3]
    books = [server._node_summary(e["node"]) for e in edges]
    assert all(b["title"] and b["author"] and b["url"] for b in books)


@_NO_ROUTE_WHILE_BLOCKED
def test_popular_books_month_paginates_live():
    """While GraphQL is challenged the tool returns the chart page's entries
    with its blocked note (#499); handled as in the reviews test past 30."""
    res = server.popular_books(2025, 12, limit=35)  # month (Book nodes), >1 page
    assert [b["rank"] for b in res["books"][:3]] == [1, 2, 3]
    assert all(b["title"] and b["url"] for b in res["books"])
    if res.get("note") == server._CHART_BLOCKED_NOTE and res["returned"] < 35:
        # The chart page embeds about 15 entries; a GraphQL page holds 30.
        assert 10 <= res["returned"] <= server._POPULAR_PAGE_SIZE
        assert res["returned"] == len(res["books"])
        assert res["has_more"] is True
        raise GraphQLBlocked(res["note"])
    assert res["returned"] == 35


def test_popular_books_rejects_bad_month_live():
    with pytest.raises(ValueError):
        server.popular_books(2025, 13)


def test_compare_books_live():
    res = server.compare_books(["54493401", "11870085-the-fault-in-our-stars"])
    assert res["compared"] == 2
    ratings = [b["average_rating"] for b in res["books"]]
    assert ratings == sorted(ratings, reverse=True)  # ranked best-first
    top = res["books"][0]
    assert 0 <= top["pct_positive"] <= 100
    assert 0 <= top["pct_critical"] <= 100
    assert top["url"]


def test_compare_books_reports_bad_id_live():
    res = server.compare_books(["54493401", "definitely-not-a-real-book-id-x"])
    # the good one still ranks; the bad one is reported, not fatal
    assert any("error" in b for b in res["books"])
    assert any(b.get("title") == "Project Hail Mary" for b in res["books"])


# #421: since Oct 2026 Goodreads answers /review/list_rss/{uid} with 404 for
# every user, so get_shelf raises ShelfFeedUnavailable. Not strict: these pass
# again on their own if Goodreads restores the feed. `raises` keeps any other
# failure (a profile-scrape regression, say) a real failure.
_FEED_GONE = pytest.mark.xfail(
    raises=server.ShelfFeedUnavailable,
    strict=False,
    reason="shelf RSS feed answers 404 since Oct 2026: "
    "https://github.com/Danathar/goodreads-mcp/issues/421",
)


@_FEED_GONE
def test_get_shelf_rss_live():
    # user 1 (Otis Chandler, GR founder) has a large public 'read' shelf
    items = server.get_shelf("read", user_id="1", page=1)
    assert items, "shelf RSS returned no items"
    assert items[0]["title"]
    assert items[0]["book_id"]


@_FEED_GONE
def test_get_shelf_refuses_an_unknown_shelf_live():
    """#204: the feed answers an unknown name with the whole library; only
    the channel title tells, and get_shelf must read it."""
    with pytest.raises(ValueError, match="no shelf named"):
        server.get_shelf("definitely-not-a-shelf-xyz", user_id="1")


def test_a_ping_is_answered_while_a_tool_call_is_in_flight_live():
    """The server over stdio answers a ping while get_reviews pages Goodreads.

    Before #92 a ping sent during a tool call was answered only when the tool
    returned: its round trip was the rest of the tool's run (0.98 s of a
    1.28 s call when this was written; 1.4-1.9 s in the issue). Now it is a
    hop over the pipe. The bound is relative, half of what the tool still had
    to run, so a slow Goodreads cannot turn a pass into a flake; a Goodreads
    too fast to be pinged mid-call skips rather than proves nothing.
    """
    import asyncio
    import sys
    import time

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    delay = 0.2  # seconds into the call to send the ping
    timings: dict[str, float] = {}

    async def main() -> None:
        # The SDK hands a child a trimmed environment by default; keep ours so
        # the child resolves and reaches Goodreads the same way this test does.
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "goodreads_mcp.server"],
            env=dict(os.environ),
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as s:
            await s.initialize()

            async def tool() -> None:
                t0 = time.perf_counter()
                result = await s.call_tool(
                    "get_reviews", {"book_id": "54493401", "limit": 100}
                )
                timings["tool"] = time.perf_counter() - t0
                assert not result.isError, result.content

            async def ping() -> None:
                await asyncio.sleep(delay)
                t0 = time.perf_counter()
                await s.send_ping()
                timings["ping"] = time.perf_counter() - t0

            await asyncio.gather(tool(), ping())

    asyncio.run(main())
    remaining = timings["tool"] - delay
    if remaining < 0.2:
        pytest.skip(f"get_reviews took {timings['tool']:.2f}s; too fast to ping mid-call")
    assert timings["ping"] < remaining / 2, (
        f"ping sent {delay}s into a {timings['tool']:.2f}s tool call was answered "
        f"after {timings['ping']:.2f}s: the server waited for the tool to return"
    )


@pytest.mark.xfail(
    raises=(server.ShelfFeedUnavailable, PageChallenged),
    strict=False,
    reason="the profile page is challenged intermittently (#548) and the shelf "
    "RSS feed answers 404 since Oct 2026 (#421)",
)
@_page_challenged
def test_list_shelves_live():
    """#91: the only HTML scrape, and the one this suite never covered. The
    review-list page went behind a login and the tool returned [] for
    everyone for as long as nobody ran it by hand."""
    shelves = server.list_shelves(user_id="1")
    assert shelves, "profile page carried no shelf links"
    # the exclusive shelves every account has ...
    assert {"read", "to-read", "currently-reading"} <= set(shelves)
    # ... and at least one custom shelf, which the page links as ?tag=
    custom = [s for s in shelves if s not in ("read", "to-read", "currently-reading", "did-not-finish")]
    assert custom, "no custom shelves found; is tag= no longer read?"
    # a listed custom shelf must be a name the RSS feed accepts
    assert server.get_shelf(custom[0], user_id="1"), f"RSS rejected shelf {custom[0]!r}"
