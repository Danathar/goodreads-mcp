# Diagnose a parsing regression

Goodreads changes its markup and API shapes without notice. This is the most
common way this server breaks, and offline tests cannot catch it — they run on
fixtures.

---

A goodreads-mcp tool is returning wrong or empty data. Diagnose it.

1. Reproduce against the live site, not fixtures:
   `GOODREADS_LIVE=1 pytest tests/e2e -v -k <tool_name>`
   Offline passing + live failing points at an upstream change, but rule out
   the cheaper explanations first: a recent local change to request
   construction or parsing that the fixtures don't represent, a transient
   network failure, or rate limiting (429/503 exhausting the retries).
   Re-run once, and check `git log` on the tool's code path before concluding
   Goodreads moved.

2. Identify which surface the tool uses (JSON autocomplete,
   `__NEXT_DATA__`, AppSync GraphQL, for `list_shelves` only — a
   best-effort HTML scrape, or, for `get_shelf`, shelf RSS, which Goodreads
   has answered with 404 since Oct 2026) — see AGENTS.md. While GraphQL is
   blocked, `author_books`, `get_editions` and `book_lists` may also read page
   markup (the exception there); `author_books` and `get_editions` do so
   today.

3. Check the usual suspects in order:
   - `WAFChallenge` raised → the path is now WAF-gated. Find an alternate
     endpoint (`.xml` book page, JSON autocomplete). Do not try to solve
     the challenge.
   - `ValueError` from `graphql_config` (such as "GraphQL config discovery
     failed: No AppSync endpoint found in bundle. Legacy pair fallback: No
     AppSync (key, endpoint) pair found in bundle.") → config discovery
     broke: the discovery pages or their `_app` bundle changed shape, so the
     discovery regexes in `client.py` need updating. The message names the
     primary path's failure first; start there, not with the legacy pair.
   - `httpx.HTTPStatusError` with 401/403 from a GraphQL call → key/endpoint
     rotation that re-discovery did not fix. `graphql` already re-discovers
     once on a 401/403, so a fresh `graphql_config` still found a stale or
     wrong pair; check what `graphql_config(force=True)` returns.
   - `GraphQLError` → AppSync failed the query itself. With no `data`, it
     rejected the document: a schema change (a field or argument was
     renamed; the message reads like "Validation error of type
     FieldUndefined"), not a rotated key. Compare the query document in
     `server.py` with the error. When a root field failed instead, the
     message starts with that field and its `errorType` (such as
     `Throttling`); that is Goodreads refusing the request, not a parse
     regression.
   - Empty/None fields from `__NEXT_DATA__` → Apollo state keys were renamed.
     Fetch the page, dump the blob, and diff the shape against what the
     parser expects.
   - `list_shelves` empty → it regexes `shelf=` and `tag=` params out of the
     HTML of the profile page `/user/show/{uid}`, so it's the most
     markup-fragile tool here. Fetch that page and check whether the
     bookshelves module still links shelves with a `shelf=` or `tag=` query
     param. A private profile and a sign-in redirect raise `LoginRequired`
     rather than returning `[]` (#91); if you see `[]` for a public user,
     the links moved.

4. Fix the parser, then add or update an offline fixture test covering the new
   shape so the regression is caught next time.

5. Re-run both suites: `pytest -q` and `GOODREADS_LIVE=1 pytest tests/e2e -v`.

Constraints: read-only, no auth, don't increase request rate.
