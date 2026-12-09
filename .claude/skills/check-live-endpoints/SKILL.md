---
name: check-live-endpoints
description: Verify the unofficial Goodreads endpoints this server depends on are still working, and identify which surface broke. Use when a tool returns empty or wrong data, before a release, or when you suspect Goodreads changed its markup, WAF posture, or GraphQL config.
---

# Check live endpoints

This server rides five unofficial Goodreads surfaces. They break without
notice, and the offline test suite runs on fixtures so it cannot detect it.
This skill checks the real thing.

## Run the live suite

```bash
GOODREADS_LIVE=1 pytest tests/e2e -v
```

Offline passing + live failing *suggests* an upstream change, but it isn't
proof — the offline suite runs on fixtures, so it can equally miss a local
regression in request construction or parsing. Before concluding Goodreads
moved, rule out:

- **a recent local change** — `git log` the tool's code path; re-run the live
  test at the previous commit if there's any doubt
- **transient network failure** — re-run once
- **rate limiting** — repeated 429/503 can exhaust the retries and surface as
  a parse failure downstream

## Read the failure by surface

| symptom | surface | what happened |
|---|---|---|
| `WAFChallenge` raised | HTML pages | AWS WAF now gates that path (HTTP 202) |
| `GraphQLBlocked` raised (message cites #499) | AppSync GraphQL | a subclass of `WAFChallenge`: AppSync answered the POST with the WAF challenge, as it has since Dec 2026. Not a key rotation and not a schema change. The challenge is intermittent and the client keeps no block window, so each call tries again: a tool with a page fallback (`get_reviews` unfiltered, `popular_books` first page, `series_books` from the book and series pages, `similar_books` from the similar-books page, `author_books` from the author's books page, `get_editions` from the editions page, `book_lists` from the book's lists page) passes when its own call is challenged, and the rest fail until Goodreads lifts the block or their page routes land. The live tests for the cases with no route (filtered, sorted, searched or later-page reviews, `popular_books` past the first chart page, `test_graphql_config_resolves_live`) are xfail for it (#499), so one of those failing for any other reason is real. A challenge on a later page of a walk is not a failure: every paginated tool returns what it read, with `has_more` true and a `note` (#514). `series_books` alone reads its series page instead, and returns what it read only when that page cannot be read |
| `LoginRequired` raised | HTML pages | the path redirected to `/user/sign_in` (the review-list page did in Sep 2026, #91), or the profile is private |
| `GraphQLError` raised | AppSync GraphQL | with no `data`, the query was rejected: a schema field or argument was renamed. A message that starts with a root field and its `errorType` (such as `Throttling`) is Goodreads failing that field, not a rename |
| `httpx.HTTPStatusError` 401/403 | AppSync GraphQL | key or endpoint rotated, and the one forced re-discovery did not fix it |
| `ValueError` from `graphql_config` | AppSync GraphQL | the discovery page or its `_app` bundle changed shape |
| `ValueError: No __NEXT_DATA__ blob` | page JSON | page is no longer Next.js, or is WAF-gated |
| `ValueError: No series list on the series page` | series page (`/series/{id}`) | the Rails page lost its `SeriesList` React props, so `series_books` has nothing to read; raised on purpose so a drifted page never reads as an empty series. If books still list but `has_more` looks wrong, check `FullPagePaginationControls`: its `numWorks` is the series total that drives `has_more` |
| `ValueError: No similar-books list on the page` | similar-books page (`/book/similar/{work_id}`) | the page lost its `SimilarBooksList` React props, so `similar_books` has nothing to read; raised on purpose so this never reads as "no similar books" |
| `ValueError: No works list on the author page` | author's books page (`/author/list/{author_id}`) | the page lost its `schema.org/Book` table rows, or no row has a readable `bookTitle` link: the markup `author_books` reads (the page embeds no JSON for its works), so it has nothing to read; raised on purpose so this never reads as an author with no books. If works still list but fields are null, compare a row with `tests/fixtures/author-list-153394.html` |
| `ValueError: No editions list on the editions page` | editions page (`/work/editions/{work_id}`) | the page lost its `elementList` blocks, or no block has a readable `bookTitle` link: the markup `get_editions` reads (the page embeds no JSON for its editions), so it has nothing to read; raised on purpose so this never reads as a book with no editions. If editions still list but fields are null, compare a block with `tests/fixtures/editions-2792775.html` |
| fields present but `None` | page JSON / GraphQL | Apollo state keys or schema fields renamed |
| `ShelfFeedUnavailable` raised | shelf RSS | the feed answered 404; expected since Oct 2026 (#421), when Goodreads stopped serving it for every user, and the three live feed tests are xfail for it |
| RSS returns no items | shelf RSS | feed shape changed (a private profile raises `LoginRequired` instead, read off `/user/show/{uid}` when page 1 is empty, #358) |
| `ValueError: Autocomplete answered with ...` | search autocomplete | the endpoint answered with something other than a JSON list of books |
| `list_shelves` returns `[]` | scraped HTML | `shelf=`/`tag=` links gone from the bookshelves module of `/user/show/{uid}` |

## Confirm GraphQL config still resolves

```bash
python -c "
from goodreads_mcp.client import GoodreadsClient
e, k = GoodreadsClient().graphql_config(force=True)
print(e); print(k[:8] + '...')
"
```

Expect an `appsync-api` endpoint ending in `/graphql` and a key starting
`da2-`. If this fails, the discovery code in `client.py` needs updating:
`APP_CHUNK_RE`, `NEXT_DATA_RE`, `APPSYNC_KEY_RE`, `APPSYNC_ENDPOINT_RE` and
`APPSYNC_PAIR_RE`, plus the `parse_page_api_key`, `parse_appsync_endpoint` and
`parse_appsync_config` parsers around them. Start with `parse_appsync_endpoint`
— it is on the primary path, while `parse_appsync_config` and its paired
`APPSYNC_PAIR_RE` only run as the legacy fallback. The error says the same:
it reads `GraphQL config discovery failed: <primary failure> Legacy pair
fallback: <fallback failure>`, primary first. Discovery tries each page in
`CONFIG_DISCOVERY_PATHS` in turn, so a message naming every page means all of
them failed. Never respond by hardcoding a key or endpoint.

## After fixing

Add or update an offline fixture test covering the new shape, so the next
occurrence is caught by `pytest -q`. Then re-run both suites.
