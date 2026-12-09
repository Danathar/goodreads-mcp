# Copilot instructions

Full guidance lives in [AGENTS.md](../AGENTS.md). The essentials, inline:

- **Read-only MCP server** for public Goodreads data. No login, no cookies, no
  writes, no credentials. Don't suggest write operations — they're out of scope.
- **Goodreads has no public API** (since Dec 2020). Tools ride shelf RSS (answered
  404 since Oct 2026; build nothing new on it), the JSON autocomplete endpoint, the `__NEXT_DATA__` blob on Next.js pages, an
  AppSync GraphQL backend, and — for `list_shelves` only — a best-effort HTML
  scrape of the public profile page `/user/show/{uid}`.
- **On Next.js book pages, parse `__NEXT_DATA__` / Apollo state, not the
  markup.** `list_shelves` is the deliberate exception: shelf *names* have no
  structured surface, so it regexes `shelf=` and `tag=` params out of the
  profile page. Don't extend scraping to data reachable another way.
  While GraphQL is blocked, `author_books`, `get_editions` and `book_lists` may
  also read page markup, only under the exception in AGENTS.md.
- **Book HTML pages are behind an AWS WAF JS challenge** returning HTTP 202.
  Fetch book pages via the `.xml`-suffixed path, as `get_book` does.
- **Never hardcode the GraphQL API key or endpoint.** They're resolved at
  runtime in `client.graphql_config` so rotations self-heal.
- **Don't increase request rate.** Single shared client, exponential backoff on
  429/503, browser-faithful headers.
- **Tests:** `pytest -q` is offline and fixture-based (CI runs it with a 55%
  coverage gate). CI also fails on a branch outcome in the package that no
  test takes, unless it carries the no-branch pragma (see AGENTS.md).
  `GOODREADS_LIVE=1 pytest tests/e2e -v` hits the network — run it whenever you change parsing.
- Keep `pyproject.toml` and `manifest.json` versions in sync.
