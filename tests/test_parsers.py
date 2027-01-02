"""Offline unit tests for the pure parsing/config logic (no network)."""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest

from goodreads_mcp.client import (
    GoodreadsClient,
    WAFChallenge,
    _is_waf_challenge,
    parse_appsync_config,
    parse_appsync_endpoint,
    parse_int,
    parse_page_api_key,
    parse_rating,
)
from goodreads_mcp.server import _clean_text, _legacy_id, _ms_to_iso


# ----------------------------------------------------------------- text utils


def test_clean_text_strips_html_and_collapses_whitespace():
    raw = '<p>Great   book!</p>\n<br/>  <a href="x">link</a>'
    assert _clean_text(raw) == "Great book! link"


def test_clean_text_unescapes_entities():
    assert _clean_text("Tom &amp; Jerry &lt;3") == "Tom & Jerry <3"


def test_clean_text_drops_inline_tags_without_a_space():
    assert _clean_text("In <i>Catching Fire</i>, the") == "In Catching Fire, the"


def test_clean_text_keeps_a_word_with_an_inline_tag_in_it_whole():
    assert _clean_text("<i>un</i>conditionally") == "unconditionally"


def test_clean_text_turns_block_tags_into_a_space():
    assert _clean_text("<blockquote>quote</blockquote>after") == "quote after"
    assert _clean_text("one<BR/>two<br>three<P class='x'>four</p>five") == (
        "one two three four five"
    )


# Every tag _clean_text treats as a line or block break, as #391/#392 lists
# them. The tests above cover br, p and blockquote; without these rows any of
# the others could leave the list and "<li>One</li><li>Two</li>" would read
# "OneTwo" with no test going red.
_BLOCK_TAGS = [
    "br", "p", "div", "blockquote", "li", "ul", "ol",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "tr", "td", "th", "table",
]


@pytest.mark.parametrize("tag", _BLOCK_TAGS)
def test_clean_text_turns_each_block_tag_into_a_space(tag):
    assert _clean_text(f"one<{tag}>two</{tag}>three") == "one two three"
    assert _clean_text(f"one<{tag.upper()} class='x'>two<{tag}/>three") == "one two three"


def test_clean_text_turns_a_list_into_separate_words():
    html = "Includes:<ul><li>Dune</li><li>Dune Messiah</li></ul>and more"
    assert _clean_text(html) == "Includes: Dune Dune Messiah and more"


def test_clean_text_turns_a_table_into_separate_words():
    html = "<table><tr><th>Book</th><th>Year</th></tr><tr><td>Dune</td><td>1965</td></tr></table>"
    assert _clean_text(html) == "Book Year Dune 1965"


def test_clean_text_handles_none_and_empty():
    assert _clean_text(None) == ""
    assert _clean_text("") == ""


def test_ms_to_iso_converts_epoch_millis():
    # 1600396415413 ms = 2020-09-18 (UTC)
    assert _ms_to_iso(1600396415413) == "2020-09-18"


def test_ms_to_iso_handles_falsy_and_bad_input():
    assert _ms_to_iso(0) is None
    assert _ms_to_iso(None) is None
    assert _ms_to_iso("not-a-number") is None
    assert _ms_to_iso(10**20) is None


def test_ms_to_iso_converts_pre_1970_dates():
    # get_book("5470") publicationTime (live value): 1 July 1950.
    assert _ms_to_iso(-615488400000) == "1950-07-01"


def test_ms_to_iso_does_not_depend_on_c_runtime_negative_timestamps(monkeypatch):
    # The Windows C runtime makes fromtimestamp raise OSError(22) for
    # negative input; simulate it so the conversion is proven not to use it.
    import goodreads_mcp.server as server

    class WindowsDatetime(datetime):
        @classmethod
        def fromtimestamp(cls, t, tz=None):
            if t < 0:
                raise OSError(22, "Invalid argument")
            return super().fromtimestamp(t, tz)

    monkeypatch.setattr(server, "datetime", WindowsDatetime)
    assert _ms_to_iso(-615488400000) == "1950-07-01"
    assert _ms_to_iso(1600396415413) == "2020-09-18"


def test_legacy_id_extracts_numeric():
    assert _legacy_id("54493401") == 54493401
    assert _legacy_id("54493401-project-hail-mary") == 54493401


def test_legacy_id_rejects_non_numeric():
    with pytest.raises(ValueError):
        _legacy_id("project-hail-mary")


# --------------------------------------------------------- appsync config


# Mimics the multi-environment config embedded in the _app JS bundle.
BUNDLE = (
    'foo({"Dev":{"auth":{"appsync":{"apiKey":'
    '"da2-devkey00000000000000000","endpoint":'
    '"https://dev.appsync-api.us-east-1.amazonaws.com/graphql",'
    '"region":"us-east-1"},"showAds":true,"shortName":"Dev"},'
    '"Prod":{"appsync":{"apiKey":'
    '"da2-prodkey0000000000000000","endpoint":'
    '"https://prod.appsync-api.us-east-1.amazonaws.com/graphql",'
    '"region":"us-east-1"},"showAds":true,"shortName":"Prod"}}})'
)


def test_parse_appsync_config_picks_prod():
    endpoint, key = parse_appsync_config(BUNDLE)
    assert key == "da2-prodkey0000000000000000"
    assert endpoint == "https://prod.appsync-api.us-east-1.amazonaws.com/graphql"


def test_appsync_parsers_find_prod_when_other_environments_follow_it():
    others = BUNDLE.replace("prod", "beta").replace('"Prod"', '"Beta"')
    endpoint = "https://prod.appsync-api.us-east-1.amazonaws.com/graphql"

    assert parse_appsync_endpoint(BUNDLE + others) == endpoint
    assert parse_appsync_config(BUNDLE + others) == (endpoint, "da2-prodkey0000000000000000")


def test_parse_appsync_config_falls_back_to_first_pair():
    no_prod = BUNDLE.replace('"shortName":"Prod"', '"shortName":"Staging"')
    endpoint, key = parse_appsync_config(no_prod)
    assert key == "da2-devkey00000000000000000"
    # Key and endpoint come from the same pair: a dev key sent to the prod
    # endpoint (or the reverse) is refused, and the error would not say why.
    assert endpoint == "https://dev.appsync-api.us-east-1.amazonaws.com/graphql"


def test_parse_appsync_config_raises_when_absent():
    with pytest.raises(ValueError):
        parse_appsync_config("var x = 1; // no appsync here")


def test_parse_appsync_endpoint_picks_prod_without_bundle_key():
    bundle = BUNDLE.replace(
        '"apiKey":"da2-devkey00000000000000000",', '"apiKey":"",'
    ).replace(
        '"apiKey":"da2-prodkey0000000000000000",', '"apiKey":"",'
    )
    assert parse_appsync_endpoint(bundle) == (
        "https://prod.appsync-api.us-east-1.amazonaws.com/graphql"
    )


def _page(api_key: str | None) -> str:
    page_props = {"dataSource": "Production"}
    if api_key is not None:
        page_props["apiKey"] = api_key
    payload = {"props": {"pageProps": page_props}}
    return (
        '<script src="/_next/static/chunks/pages/_app-deadbeef.js"></script>'
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script>"
    )


def test_parse_page_api_key_reads_next_page_props():
    assert parse_page_api_key(_page("da2-pagekey0000000000000000")) == (
        "da2-pagekey0000000000000000"
    )
    assert parse_page_api_key(_page(None)) is None
    assert parse_page_api_key(_page("not-an-appsync-key")) is None


def test_graphql_config_combines_page_key_with_bundle_endpoint():
    bundle = BUNDLE.replace(
        '"apiKey":"da2-devkey00000000000000000",', '"apiKey":"",'
    ).replace(
        '"apiKey":"da2-prodkey0000000000000000",', '"apiKey":"",'
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            text=(
                _page("da2-pagekey0000000000000000")
                if request.url.path == "/giveaway"
                else bundle
            ),
        )
    )
    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url="https://www.goodreads.com", transport=transport
    )

    assert client.graphql_config() == (
        "https://prod.appsync-api.us-east-1.amazonaws.com/graphql",
        "da2-pagekey0000000000000000",
    )


def test_graphql_config_uses_legacy_bundle_if_page_key_is_invalid():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            text=(
                _page("not-an-appsync-key")
                if request.url.path == "/giveaway"
                else BUNDLE
            ),
        )
    )
    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url="https://www.goodreads.com", transport=transport
    )

    assert client.graphql_config() == (
        "https://prod.appsync-api.us-east-1.amazonaws.com/graphql",
        "da2-prodkey0000000000000000",
    )


def test_graphql_config_does_not_hide_discovery_failure_with_stale_key():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            text=(
                _page(None)
                if request.url.path == "/giveaway"
                else "var config = {};"
            ),
        )
    )
    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url="https://www.goodreads.com", transport=transport
    )

    with pytest.raises(ValueError, match="No AppSync"):
        client.graphql_config()


def test_graphql_401_rediscovers_page_key_before_retry():
    bundle = BUNDLE.replace(
        '"apiKey":"da2-devkey00000000000000000",', '"apiKey":"",'
    ).replace(
        '"apiKey":"da2-prodkey0000000000000000",', '"apiKey":"",'
    )
    page_keys = iter(
        ("da2-expired000000000000000000", "da2-fresh00000000000000000000")
    )
    posted_keys = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/giveaway":
            return httpx.Response(200, text=_page(next(page_keys)))
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=bundle)
        posted_keys.append(request.headers["x-api-key"])
        if request.headers["x-api-key"].startswith("da2-expired"):
            return httpx.Response(401, json={"message": "Unauthorized"})
        return httpx.Response(200, json={"data": {"ping": "pong"}})

    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url="https://www.goodreads.com", transport=httpx.MockTransport(handler)
    )

    assert client.graphql("query { ping }") == {"ping": "pong"}
    assert posted_keys == [
        "da2-expired000000000000000000",
        "da2-fresh00000000000000000000",
    ]


# ------------------------------------------------------------------- shelf RSS


SHELF_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>Dune</title>
    <author_name>Frank Herbert</author_name>
    <book_id>234225</book_id>
    <isbn>0441013597</isbn>
    <average_rating>4.27</average_rating>
    <user_rating>5</user_rating>
    <user_shelves>sci-fi, favorites</user_shelves>
    <user_date_added>Mon, 01 Jan 2024 00:00:00 -0800</user_date_added>
    <user_read_at>Tue, 02 Jan 2024 00:00:00 +0000</user_read_at>
    <book_published>1965</book_published>
    <book_image_url>https://img.example/dune_small.jpg</book_image_url>
    <book_large_image_url><![CDATA[https://img.example/dune.jpg]]></book_large_image_url>
    <num_pages>528</num_pages>
    <user_review><![CDATA[Great.<br />Read twice.]]></user_review>
    <link>https://www.goodreads.com/review/show/1</link>
  </item>
  <item>
    <title>Neuromancer</title>
    <author_name>William Gibson</author_name>
    <book_id>22328</book_id>
  </item>
  <item>
    <title>Unrated</title>
    <book_id>1</book_id>
    <user_rating>0</user_rating>
    <user_date_added>sometime last week</user_date_added>
    <user_read_at></user_read_at>
    <book_published></book_published>
    <book_image_url>https://img.example/only_small.jpg</book_image_url>
    <num_pages></num_pages>
    <user_review></user_review>
  </item>
</channel></rss>"""


def test_parse_shelf_rss_full_item():
    _, items = GoodreadsClient.parse_shelf_rss(SHELF_RSS)
    assert len(items) == 3
    first = items[0]
    assert first["title"] == "Dune"
    assert first["author"] == "Frank Herbert"
    assert first["book_id"] == "234225"
    assert first["my_rating"] == 5
    assert first["average_rating"] == 4.27
    assert first["shelves"] == "sci-fi, favorites"
    assert first["year_published"] == 1965
    assert first["date_added"] == "2024-01-01"
    assert first["date_read"] == "2024-01-02"
    assert first["cover"] == "https://img.example/dune.jpg"
    assert first["pages"] == 528
    assert first["my_review"] == "Great.<br />Read twice."


def test_parse_shelf_rss_unrated_and_blank_values_are_none():
    _, items = GoodreadsClient.parse_shelf_rss(SHELF_RSS)
    unrated = items[2]
    assert unrated["my_rating"] is None  # "0" means unrated, not zero stars
    assert unrated["year_published"] is None
    assert unrated["pages"] is None
    assert unrated["my_review"] is None
    assert unrated["date_read"] == ""
    # An unparseable date is kept as the feed sent it.
    assert unrated["date_added"] == "sometime last week"
    # Falls back to the smaller cover when there is no large one.
    assert unrated["cover"] == "https://img.example/only_small.jpg"


def test_parse_shelf_rss_missing_fields_default_empty():
    _, items = GoodreadsClient.parse_shelf_rss(SHELF_RSS)
    second = items[1]
    assert second["title"] == "Neuromancer"
    assert second["isbn"] == ""
    assert second["my_rating"] is None
    assert second["year_published"] is None
    assert second["cover"] is None
    assert second["pages"] is None
    assert second["my_review"] is None
    assert second["date_added"] == ""
    assert second["average_rating"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("4.29", 4.29),
        (" 4.00 ", 4.0),
        (4.36, 4.36),
        (4, 4.0),
        ("", None),
        ("n/a", None),
        ("nan", None),
        ("inf", None),
        (None, None),
        (True, None),
        ({}, None),
    ],
)
def test_parse_rating(value, expected):
    assert parse_rating(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2019", 2019),
        (" 352 ", 352),
        ("0", 0),
        ("", None),
        ("1.5", None),
        ("-3", None),
        # str.isdigit() accepts these, but int() rejects the first and reads
        # the second as 12: a feed count is ASCII digits or it is no count.
        ("\u00b2", None),
        ("\u0661\u0662", None),
        (None, None),
        (True, None),
        (False, None),
    ],
)
def test_parse_int(value, expected):
    assert parse_int(value) == expected


# ----------------------------------------------------------------- next_data


def test_parse_next_data_extracts_json():
    payload = {"props": {"pageProps": {"apolloState": {"Book:1": {"title": "X"}}}}}
    html = (
        '<html><body><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps(payload)
        + "</script></body></html>"
    )
    parsed = GoodreadsClient.parse_next_data(html)
    assert parsed["props"]["pageProps"]["apolloState"]["Book:1"]["title"] == "X"


def test_parse_next_data_missing_blob_raises():
    with pytest.raises(ValueError, match="__NEXT_DATA__"):
        GoodreadsClient.parse_next_data("<html><body>nothing here</body></html>")


# --------------------------------------------------------------- WAF detection


WAF_BODY = (
    "<!DOCTYPE html><html><head><script>"
    "window.awsWafCookieDomainList = [];</script></head>"
    '<body><div id="challenge-container"></div></body></html>'
)


def _resp(status: int, body: str, content_type: str = "text/html") -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": content_type}, text=body
    )


def test_waf_challenge_detected_on_202_html():
    assert _is_waf_challenge(_resp(202, WAF_BODY)) is True


def test_waf_not_flagged_on_200():
    assert _is_waf_challenge(_resp(200, WAF_BODY)) is False


def test_waf_not_flagged_on_normal_202():
    assert _is_waf_challenge(_resp(202, "<html>queued</html>")) is False


def test_waf_not_flagged_on_json_202():
    assert _is_waf_challenge(_resp(202, "{}", content_type="application/json")) is False
    # Data that only mentions a marker is not the challenge page.
    quoted = json.dumps({"description": "challenge-container"})
    assert _is_waf_challenge(_resp(202, quoted, content_type="application/json")) is False


def test_request_raises_on_waf_challenge():
    client = GoodreadsClient()
    transport = httpx.MockTransport(
        lambda req: _resp(202, WAF_BODY)
    )
    client._client = httpx.Client(base_url="https://example.test", transport=transport)
    with pytest.raises(WAFChallenge):
        client.get("/book/show/1")
