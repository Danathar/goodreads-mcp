"""Offline tests for client.py's failure paths.

These are the branches that decide whether a Goodreads-side failure surfaces
as a clear error or as silently wrong data. The live suite cannot reach them:
a healthy Goodreads never returns a 503, a bundle with no Prod marker, or a
GraphQL body without `data`. Only fabricated responses get here, which is why
the live tier covers *less* of this module than the offline one.
"""

from __future__ import annotations

import email.utils
import json
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from goodreads_mcp.client import (
    CONFIG_DISCOVERY_FALLBACK_PATH,
    CONFIG_DISCOVERY_PATH,
    MAX_RETRY_AFTER,
    SIGN_IN_PATH,
    WAF_MARKERS,
    GoodreadsClient,
    GraphQLError,
    LoginRequired,
    WAFChallenge,
    is_rate_limited,
    parse_appsync_endpoint,
    parse_page_api_key,
)


def _client(handler, **kw) -> GoodreadsClient:
    client = GoodreadsClient(**kw)
    client._client = httpx.Client(
        base_url="https://www.goodreads.com", transport=httpx.MockTransport(handler)
    )
    return client


# --------------------------------------------------------- _request backoff


def test_request_retries_a_429_then_returns_the_success(monkeypatch):
    statuses = iter((429, 200))
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)

    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(statuses)
        attempts.append(status)
        return httpx.Response(status, text="body")

    resp = _client(handler).get("/anything")

    assert resp.status_code == 200
    assert attempts == [429, 200]


def test_request_gives_up_after_max_retries_and_raises(monkeypatch):
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(503, text="unavailable")

    client = _client(handler, max_retries=3)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        client.get("/anything")

    assert excinfo.value.response.status_code == 503
    # The last attempt must raise_for_status() rather than sleep and loop.
    assert len(attempts) == client.max_retries + 1 == 4


@pytest.mark.parametrize("status", [400, 403, 404, 408, 429, 500, 502, 503, 504])
def test_the_statuses_retried_are_the_ones_callers_stop_on(monkeypatch, status):
    """`_request` backs off on a status exactly when the error it gives up with
    is one `is_rate_limited` tells callers to stop on. graphql_config and
    compare_books used to spell (429, 503) out again by hand, so a change to
    the retry set could leave them requesting more after the client gave up."""
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(status)
        return httpx.Response(status, text="refused")

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        _client(handler, max_retries=1).get("/anything")

    retried = len(attempts) == 2
    assert retried == is_rate_limited(excinfo.value) == (status in (429, 503))


@pytest.mark.parametrize(
    "error", [WAFChallenge("challenge"), LoginRequired("sign in"), ValueError("x")]
)
def test_errors_without_a_status_are_not_rate_limits(error):
    assert not is_rate_limited(error)


def test_a_default_client_gives_up_after_three_retries(monkeypatch):
    """The production client is built with no arguments, so its default is the
    retry budget Goodreads actually sees. Every other test here passes
    max_retries explicitly; this one pins the default. Raising it is extra load
    on a rate-limited site, which docs/strategy.md says needs a reason."""
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(429, text="slow down")

    with pytest.raises(httpx.HTTPStatusError):
        _client(handler).get("/anything")

    assert len(attempts) == 4


def test_request_backoff_delay_doubles(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", slept.append)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    with pytest.raises(httpx.HTTPStatusError):
        _client(handler, max_retries=3).get("/anything")

    # One sleep per retry, not per attempt: the final attempt raises instead.
    assert len(slept) == 3
    # delay doubles from 1.0; each sleep adds up to 0.5s of jitter on top.
    for base, actual in zip((1.0, 2.0, 4.0), slept):
        assert base <= actual < base + 0.5


def test_request_does_not_retry_a_404(monkeypatch):
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(404, text="nope")

    with pytest.raises(httpx.HTTPStatusError):
        _client(handler).get("/anything")

    assert len(attempts) == 1


def test_request_guard_fires_if_the_retry_loop_never_runs():
    # max_retries below zero makes the for-loop body unreachable. The guard
    # exists so that can never fall off the end returning None.
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("should not be requested")

    with pytest.raises(RuntimeError, match="unreachable"):
        _client(handler, max_retries=-1).get("/anything")


# ------------------------------------------------------------ read timeouts


def _stalling(monkeypatch, stalls: int, **kw):
    """A client whose first `stalls` requests hit a read timeout."""
    attempts: list[int] = []
    slept: list[float] = []
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", slept.append)

    def handler(request):
        attempts.append(1)
        if len(attempts) <= stalls:
            raise httpx.ReadTimeout("The read operation timed out", request=request)
        return httpx.Response(200, text="ok")

    return _client(handler, **kw), attempts, slept


def test_request_retries_a_get_read_timeout_once(monkeypatch):
    client, attempts, slept = _stalling(monkeypatch, 1)

    assert client.get("/book/similar/1").text == "ok"
    assert len(attempts) == 2
    assert len(slept) == 1 and 1.0 <= slept[0] <= 1.5


def test_request_raises_the_second_read_timeout(monkeypatch):
    client, attempts, _ = _stalling(monkeypatch, 2)

    with pytest.raises(httpx.ReadTimeout):
        client.get("/book/similar/1")
    assert len(attempts) == 2


def test_request_does_not_retry_a_post_read_timeout(monkeypatch):
    client, attempts, slept = _stalling(monkeypatch, 1)

    with pytest.raises(httpx.ReadTimeout):
        client._request("POST", "/graphql")
    assert len(attempts) == 1 and slept == []


def test_request_raises_a_read_timeout_with_no_retries_left(monkeypatch):
    client, attempts, slept = _stalling(monkeypatch, 1, max_retries=0)

    with pytest.raises(httpx.ReadTimeout):
        client.get("/book/similar/1")
    assert len(attempts) == 1 and slept == []


# ------------------------------------------------------------ Retry-After


def _http_date(seconds_from_now: float) -> str:
    when = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    return email.utils.format_datetime(when, usegmt=True)


def _retry_after_attempts(monkeypatch, status: int, retry_after: str | bytes):
    """One `status` carrying `retry_after`, then a 200. Returns (attempts, slept)."""
    slept: list[float] = []
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", slept.append)
    statuses = iter((status, 200))
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        code = next(statuses)
        attempts.append(code)
        return httpx.Response(code, headers={"Retry-After": retry_after}, text="")

    return _client(handler, max_retries=1), attempts, slept


@pytest.mark.parametrize(
    "status, retry_after, at_least",
    [
        (429, "10", 10.0),  # longer than the 1 s backoff: the header wins
        (503, "0", 1.0),  # shorter than the backoff: the backoff still applies
    ],
)
def test_request_waits_at_least_the_retry_after_seconds(
    monkeypatch, status, retry_after, at_least
):
    client, attempts, slept = _retry_after_attempts(monkeypatch, status, retry_after)

    assert client.get("/anything").status_code == 200
    assert attempts == [status, 200]
    assert len(slept) == 1 and at_least <= slept[0] < at_least + 0.5


def test_request_honours_a_retry_after_http_date(monkeypatch):
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, _http_date(20))

    assert client.get("/anything").status_code == 200
    # Whole seconds on the wire and a little test time: 18 s is a safe floor.
    assert len(slept) == 1 and 18.0 <= slept[0] < 20.5


@pytest.mark.parametrize(
    "retry_after",
    [str(int(MAX_RETRY_AFTER) + 1), _http_date(MAX_RETRY_AFTER + 600)],
    ids=["seconds", "http-date"],
)
def test_request_gives_up_at_once_when_retry_after_is_above_the_cap(
    monkeypatch, retry_after
):
    # Retrying early would be ruder than not retrying; waiting minutes is no
    # use to a tool call. One request, no sleep, and the 429 surfaces.
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, retry_after)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        client.get("/anything")

    assert excinfo.value.response.status_code == 429
    assert attempts == [429] and slept == []


def test_request_still_retries_a_retry_after_of_exactly_the_cap(monkeypatch):
    # The cap is inclusive: 30 s is waited, 31 s is refused. The test above
    # derives its value from the constant, so it cannot see the cap move.
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, "30")

    assert client.get("/anything").status_code == 200
    assert attempts == [429, 200]
    assert len(slept) == 1 and 30.0 <= slept[0] < 30.5


def test_request_refuses_a_retry_after_one_second_over_30(monkeypatch):
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, "31")

    with pytest.raises(httpx.HTTPStatusError):
        client.get("/anything")

    assert attempts == [429] and slept == []


def _offset_http_date(seconds_from_now: float, offset: str) -> str:
    """An HTTP-date written in a zone other than GMT, as some servers send it.

    "-0000" is RFC 5322's "UTC, zone unknown" and parses to a naive datetime;
    "+0200" parses to an aware one two hours ahead of UTC.
    """
    when = datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now)
    if offset == "-0000":
        return email.utils.format_datetime(when.replace(tzinfo=None))
    return email.utils.format_datetime(when.astimezone(timezone(timedelta(hours=2))))


@pytest.mark.parametrize("offset", ["-0000", "+0200"])
def test_request_honours_a_retry_after_http_date_in_any_zone(monkeypatch, offset):
    retry_after = _offset_http_date(20, offset)
    assert retry_after.endswith(offset)
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, retry_after)

    assert client.get("/anything").status_code == 200
    assert attempts == [429, 200]
    # A naive date subtracted from an aware "now" raises TypeError; an offset
    # date read as UTC waits two hours too long and is refused by the cap.
    assert len(slept) == 1 and 18.0 <= slept[0] < 20.5


@pytest.mark.parametrize(
    "retry_after",
    # A superscript two counts as a digit for str.isdigit, but not for float().
    ["soon", "Wed, 21 Oct 2015 07:28:00 GMT", "\u00b2".encode("latin-1")],
    ids=["unreadable", "date-in-the-past", "digit-that-is-not-a-number"],
)
def test_request_falls_back_to_plain_backoff_for_a_useless_retry_after(
    monkeypatch, retry_after
):
    client, attempts, slept = _retry_after_attempts(monkeypatch, 429, retry_after)

    assert client.get("/anything").status_code == 200
    assert len(slept) == 1 and 1.0 <= slept[0] < 1.5


# ------------------------------------------------------- sign-in redirects


def _sign_in_wall(gated: str):
    """A handler that login-gates one path the way Goodreads does (#91):
    302 to /user/sign_in?returnurl=..., then a 200 login form."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == gated:
            return httpx.Response(
                302, headers={"location": f"/user/sign_in?returnurl={gated}"}
            )
        if request.url.path == SIGN_IN_PATH:
            return httpx.Response(200, text="<html><form>sign in</form></html>")
        return httpx.Response(200, text=f"<html>{request.url.path}</html>")

    return handler


def _following_client(handler) -> GoodreadsClient:
    """`_client` with the redirect-following the real transport is built with,
    which is what makes a login wall arrive as a 200 rather than a 302."""
    client = GoodreadsClient()
    client._client = httpx.Client(
        base_url="https://www.goodreads.com",
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    return client


def test_request_raises_when_a_redirect_lands_on_the_sign_in_page():
    client = _following_client(_sign_in_wall("/review/list/1"))
    with pytest.raises(LoginRequired) as excinfo:
        client.get("/review/list/1")
    # The message names the path that was asked for, not the login page it
    # ended up on, so the reader knows which surface went behind a login.
    assert "/review/list/1" in str(excinfo.value)


def test_request_passes_a_redirect_that_lands_somewhere_else():
    """Goodreads 301s bare ids to slugs (/user/show/1 -> /user/show/1-otis);
    only the sign-in destination is a wall."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user/show/1":
            return httpx.Response(301, headers={"location": "/user/show/1-otis"})
        return httpx.Response(200, text="<html>profile</html>")

    resp = _following_client(handler).get("/user/show/1")
    assert resp.status_code == 200
    assert resp.url.path == "/user/show/1-otis"


def test_request_does_not_mistake_a_page_that_mentions_sign_in_for_the_wall():
    """Every Goodreads page links to /user/sign_in in its header, so the body
    cannot be the signal; only where the response actually landed is."""
    header = f'<a href="{SIGN_IN_PATH}">Sign In</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=f"<html>{header} profile</html>")

    resp = _following_client(handler).get("/user/show/1")
    assert resp.status_code == 200
    assert SIGN_IN_PATH in resp.text


# ------------------------------------------------- parse_appsync_endpoint


ENDPOINT_PROD = "https://prod.appsync-api.us-east-1.amazonaws.com/graphql"
ENDPOINT_DEV = "https://dev.appsync-api.us-east-1.amazonaws.com/graphql"


def test_parse_appsync_endpoint_raises_when_bundle_has_none():
    with pytest.raises(ValueError, match="No AppSync endpoint"):
        parse_appsync_endpoint("var x = 1; // no appsync here")


def test_parse_appsync_endpoint_accepts_a_lone_endpoint_without_prod_marker():
    bundle = f'{{"appsync":{{"endpoint":"{ENDPOINT_PROD}"}},"shortName":"Staging"}}'
    assert parse_appsync_endpoint(bundle) == ENDPOINT_PROD


def test_parse_appsync_endpoint_refuses_to_guess_between_several():
    # The ambiguity guard: several environments, no Prod marker to pick one.
    # Refusing is the contract -- "just take the first" would ship the dev
    # endpoint to users with no error.
    bundle = (
        f'{{"Dev":{{"endpoint":"{ENDPOINT_DEV}"}},"shortName":"Dev",'
        f'"Staging":{{"endpoint":"{ENDPOINT_PROD}"}},"shortName":"Staging"}}'
    )
    with pytest.raises(ValueError, match="production AppSync endpoint"):
        parse_appsync_endpoint(bundle)


# ---------------------------------------------------- parse_page_api_key


def _next_data(payload: str) -> str:
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        + payload
        + "</script>"
    )


@pytest.mark.parametrize(
    "html, why",
    [
        ("<html><body>no next data</body></html>", "no __NEXT_DATA__ blob"),
        (_next_data("{not json"), "invalid JSON"),
        (_next_data('["a", "list"]'), "payload is not an object"),
        (_next_data('{"pageProps": {}}'), "no props"),
        (_next_data('{"props": "a string"}'), "props is not an object"),
        (_next_data('{"props": {}}'), "no pageProps"),
        (_next_data('{"props": {"pageProps": 7}}'), "pageProps is not an object"),
    ],
)
def test_parse_page_api_key_returns_none_for_malformed_pages(html, why):
    # None is a *supported* outcome here -- it makes graphql_config fall back
    # to the legacy bundle pair. Each of these shapes must return rather than
    # raise, or a page-shape change becomes a hard failure instead of a
    # fallback.
    assert parse_page_api_key(html) is None, why


# -------------------------------------------------------- graphql_config


def _discovery_page(api_key: str | None, with_bundle: bool = True) -> str:
    page_props: dict = {"dataSource": "Production"}
    if api_key is not None:
        page_props["apiKey"] = api_key
    script = (
        '<script src="/_next/static/chunks/pages/_app-deadbeef.js"></script>'
        if with_bundle
        else ""
    )
    return script + _next_data(json.dumps({"props": {"pageProps": page_props}}))


LEGACY_BUNDLE = (
    '{"Prod":{"appsync":{"apiKey":"da2-legacykey00000000000000",'
    f'"endpoint":"{ENDPOINT_PROD}"' + ',"region":"us-east-1"},'
    '"shortName":"Prod"}}'
)


def test_graphql_config_raises_when_the_app_bundle_is_missing():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=_discovery_page(None, with_bundle=False))

    # First thing to break when Goodreads changes its page shell; it has to
    # say so rather than fail later as a confusing parse error.
    with pytest.raises(ValueError, match="Could not locate _app JS bundle"):
        _client(handler).graphql_config()


def test_graphql_config_falls_back_to_the_bundle_pair_when_the_page_key_is_absent():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=LEGACY_BUNDLE)
        # A page whose Next data carries no apiKey at all.
        return httpx.Response(200, text=_discovery_page(None))

    endpoint, key = _client(handler).graphql_config()

    assert (endpoint, key) == (ENDPOINT_PROD, "da2-legacykey00000000000000")


def test_graphql_config_names_the_missing_page_key_before_the_legacy_failure():
    """#355: the primary path broke, so its error comes first. Reporting only the
    legacy fallback's message sent the reader to the wrong parser."""
    bundle = f'"endpoint":"{ENDPOINT_DEV}","shortName":"Dev","endpoint":"{ENDPOINT_PROD}"'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=bundle)
        return httpx.Response(200, text=_discovery_page(None))

    with pytest.raises(ValueError) as excinfo:
        _client(handler).graphql_config()

    message = str(excinfo.value)
    assert message.startswith(
        "GraphQL config discovery failed: No page-provided AppSync key"
    )
    assert message.endswith(
        "Legacy pair fallback: No AppSync (key, endpoint) pair found in bundle."
    )
    assert f"{CONFIG_DISCOVERY_PATH}: no AppSync key" in message
    assert isinstance(excinfo.value.__cause__, ValueError)


def test_graphql_config_names_the_unidentified_endpoint_before_the_legacy_failure():
    bundle = (
        f'{{"Dev":{{"endpoint":"{ENDPOINT_DEV}"}},"shortName":"Dev",'
        f'"Staging":{{"endpoint":"{ENDPOINT_PROD}"}},"shortName":"Staging"}}'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=bundle)
        return httpx.Response(200, text=_discovery_page("da2-pagekey0000000000000000"))

    with pytest.raises(ValueError) as excinfo:
        _client(handler).graphql_config()

    assert str(excinfo.value) == (
        "GraphQL config discovery failed: Could not identify the production "
        "AppSync endpoint. Legacy pair fallback: No AppSync (key, endpoint) "
        "pair found in bundle."
    )


FALLBACK_KEY = "da2-fallbackkey00000000000"
FALLBACK_CHUNK = "/_next/static/chunks/pages/_app-feedface.js"
PROD_BUNDLE = f'"endpoint":"{ENDPOINT_PROD}","shortName":"Prod"'


def _fallback_site(first_page: httpx.Response, seen: list[str]):
    """`/giveaway` answers `first_page`; the fallback book page works."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == CONFIG_DISCOVERY_PATH:
            return first_page
        if request.url.path == CONFIG_DISCOVERY_FALLBACK_PATH:
            page = _discovery_page(FALLBACK_KEY).replace("_app-deadbeef", "_app-feedface")
            return httpx.Response(200, text=page)
        if request.url.path == FALLBACK_CHUNK:
            return httpx.Response(200, text=PROD_BUNDLE)
        return httpx.Response(404)

    return handler


@pytest.mark.parametrize(
    "first_page",
    [
        httpx.Response(200, text=_discovery_page("da2-pagekey0000000000000000", with_bundle=False)),
        httpx.Response(200, text=_discovery_page(None)),
        httpx.Response(
            202,
            headers={"content-type": "text/html"},
            text=f"<html>{WAF_MARKERS[0]}</html>",
        ),
        httpx.Response(404, text="gone"),
    ],
    ids=["no-app-bundle", "no-page-key", "waf-challenge", "http-404"],
)
def test_graphql_config_falls_through_to_the_fallback_page(first_page):
    """#370: one page moving is not an outage for every GraphQL tool."""
    seen: list[str] = []

    config = _client(_fallback_site(first_page, seen)).graphql_config()

    assert config == (ENDPOINT_PROD, FALLBACK_KEY)
    assert seen == [CONFIG_DISCOVERY_PATH, CONFIG_DISCOVERY_FALLBACK_PATH, FALLBACK_CHUNK]


def test_graphql_config_does_not_try_another_page_when_rate_limited(monkeypatch):
    # Being told to slow down is not the page moving; a second page is more load.
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    seen: list[str] = []
    handler = _fallback_site(httpx.Response(429, text="slow down"), seen)

    with pytest.raises(httpx.HTTPStatusError):
        _client(handler, max_retries=0).graphql_config()

    assert seen == [CONFIG_DISCOVERY_PATH]


def test_graphql_config_does_not_try_another_page_on_a_503(monkeypatch):
    # A 503 is the other status _request backs off on; it is load, not a move.
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)
    seen: list[str] = []
    handler = _fallback_site(httpx.Response(503, text="unavailable"), seen)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        _client(handler, max_retries=0).graphql_config()

    assert excinfo.value.response.status_code == 503
    assert seen == [CONFIG_DISCOVERY_PATH]


def test_graphql_config_names_every_page_missing_its_key():
    """Both pages carry a bundle but no key: the primary error lists each."""
    bundle = f'"endpoint":"{ENDPOINT_DEV}","shortName":"Dev","endpoint":"{ENDPOINT_PROD}"'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=bundle)
        return httpx.Response(200, text=_discovery_page(None))

    with pytest.raises(ValueError) as excinfo:
        _client(handler).graphql_config()

    assert str(excinfo.value).startswith(
        "GraphQL config discovery failed: No page-provided AppSync key on any "
        f"discovery page ({CONFIG_DISCOVERY_PATH}: no AppSync key in __NEXT_DATA__; "
        f"{CONFIG_DISCOVERY_FALLBACK_PATH}: no AppSync key in __NEXT_DATA__). "
        "Legacy pair fallback: "
    )


def test_graphql_config_names_every_discovery_page_when_all_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == CONFIG_DISCOVERY_PATH:
            return httpx.Response(200, text="<html></html>")
        return httpx.Response(404)

    with pytest.raises(ValueError) as excinfo:
        _client(handler).graphql_config()

    assert str(excinfo.value) == (
        "Could not locate _app JS bundle for config on any discovery page "
        f"({CONFIG_DISCOVERY_PATH}: no _app JS bundle reference; "
        f"{CONFIG_DISCOVERY_FALLBACK_PATH}: HTTP 404)."
    )


# --------------------------------------------------------------- graphql


def _graphql_client(graphql_handler) -> tuple[GoodreadsClient, list[bool]]:
    """A client whose config discovery is canned, so graphql() is isolated.

    Returns (client, one `force` flag per graphql_config call).
    """
    client = _client(graphql_handler)
    config_calls: list[bool] = []

    def graphql_config(force: bool = False):
        config_calls.append(force)
        return ENDPOINT_PROD, "da2-prodkey0000000000000000"

    client.graphql_config = graphql_config  # type: ignore[method-assign]
    return client, config_calls


def test_graphql_propagates_a_500_without_rediscovering_the_key(monkeypatch):
    monkeypatch.setattr("goodreads_mcp.client.time.sleep", lambda s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "boom"})

    client, config_calls = _graphql_client(handler)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        client.graphql("query { ping }")

    assert excinfo.value.response.status_code == 500
    # A 500 is not key rotation. Re-discovering would burn a round-trip and
    # mask a server-side outage as a config problem.
    assert config_calls == [False]


def test_graphql_raises_when_data_is_absent():
    errors = [{"message": "Validation failed"}]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": errors})

    client, _ = _graphql_client(handler)
    with pytest.raises(GraphQLError) as excinfo:
        client.graphql("query { ping }")

    # The message has to carry the errors; it is all a caller gets.
    assert "Validation failed" in str(excinfo.value)


def test_graphql_tolerates_errors_below_a_root_field():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {"getReviews": {"edges": [{"node": {"shelving": None}}]}},
                "errors": [
                    {
                        "path": ["getReviews", "edges", 0, "node", "shelving"],
                        "message": "review was deleted",
                    }
                ],
            },
        )

    client, _ = _graphql_client(handler)
    # GraphQL partial success: a deleted sub-resource resolves to null and the
    # rest of the query still stands. This is the other half of the line the
    # docstring draws, and it is what keeps a deleted review from failing a
    # whole page of results.
    assert client.graphql("query { ping }") == {
        "getReviews": {"edges": [{"node": {"shelving": None}}]}
    }


# ------------------------------------------- graphql 401/403 re-discovery (#247)


ENDPOINT_BUNDLE = '{"endpoint":"' + ENDPOINT_PROD + '","shortName":"Prod"}'


def _refusing_site(page_keys, refused_keys, seen, on_refusal=lambda: None):
    """Discovery serves `page_keys` in turn (the last one repeats); AppSync
    answers 403 to any key in `refused_keys` and 200 to the rest."""
    keys = list(page_keys)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            key = request.headers["x-api-key"]
            seen.append(("POST", key))
            if key in refused_keys:
                on_refusal()
                return httpx.Response(403, json={"message": "Forbidden"})
            return httpx.Response(200, json={"data": {"ok": True}})
        seen.append(("GET", request.url.path))
        if request.url.path.startswith("/_next/"):
            return httpx.Response(200, text=ENDPOINT_BUNDLE)
        key = keys.pop(0) if len(keys) > 1 else keys[0]
        return httpx.Response(200, text=_discovery_page(key))

    return handler


def test_graphql_does_not_repost_a_refused_key_that_rediscovery_returns_unchanged():
    # A refusal that is not a rotation (a WAF rule, an IP block): the page
    # keeps serving the key AppSync refuses. Posting it again cannot help.
    key = "da2-prodkey0000000000000000"
    seen: list[tuple[str, str]] = []
    client = _client(_refusing_site([key], {key}, seen))

    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError) as excinfo:
            client.graphql("query { ping }")
        assert excinfo.value.response.status_code == 403

    discovery = [("GET", "/giveaway"), ("GET", "/_next/static/chunks/pages/_app-deadbeef.js")]
    assert seen == (
        discovery + [("POST", key)] + discovery  # first call: discover, post, rediscover
        + [("POST", key)] + discovery  # second call
        + [("POST", key)] + discovery  # third call
    )


def test_graphql_rediscovers_once_for_calls_refused_together():
    # Both calls hold the old key when AppSync refuses it. The first to take
    # the config lock rediscovers; the second finds the cache already moved
    # past the key it was refused with and uses the new one.
    old, new = "da2-oldkey00000000000000000", "da2-newkey00000000000000000"
    both_refused = threading.Barrier(2, timeout=5)
    seen: list[tuple[str, str]] = []
    client = _client(_refusing_site([old, new], {old}, seen, both_refused.wait))

    results: list[object] = []

    def call() -> None:
        try:
            results.append(client.graphql("query { ping }"))
        except Exception as exc:  # surfaced through the assertion below
            results.append(exc)

    threads = [threading.Thread(target=call) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert results == [{"ok": True}, {"ok": True}]
    assert seen.count(("GET", "/giveaway")) == 2  # first discovery + one rediscovery
    assert [k for m, k in seen if m == "POST"] == [old, old, new, new]
