# Session summary

A checkpoint an agent writes at the end of a working session and reads at the
start of the next one. Its job is narrow: carry forward the things that are
true right now and would otherwise have to be rediscovered.

Standing rules go in [AGENTS.md](../AGENTS.md). Things learned by getting them
wrong go in [memory/corrections.md](memory/corrections.md). This file is the
volatile layer — **overwrite it each session**, don't append.

## Format

```markdown
## <date> — <one-line focus>

**Done:** what landed, with PR/issue numbers
**In flight:** open PRs, unmerged branches, anything half-finished
**Blocked on:** decisions or merges needed before the next step
**Watch:** anything observed but not acted on
```

Keep it to what the next session needs. If something is durable, promote it to
AGENTS.md and leave it out of here.

---

## 2026-12-06 - GraphQL browser challenge (#499), series and similar slices (#505, PR #512 and the similar PR)

**Done (PRs open):** `graphql()` raises `GraphQLBlocked` (a `WAFChallenge`)
when AppSync answers with the challenge, and keeps no block window (the
challenge is intermittent; each call tries GraphQL). Fallbacks to page
`__NEXT_DATA__` or React props, each adding a `note`: `get_reviews` with no
filter, sort or search reads the 30 reviews the `.xml` book page embeds;
`popular_books` reads the ~15 entries the chart page embeds; `series_books`
reads the `.xml` book page for the book ids and the series link, then the
`/series/{id}` page's `SeriesList` and `FullPagePaginationControls` React
props (`GoodreadsClient.parse_react_props`). `series_books` `is_primary` is
null in that fallback (the page does not say). `similar_books` reads the work
id off the lookup (`work{ id legacyId }`) or the `.xml` book page, then the
`SimilarBooksList` props of `/book/similar/{work_id}` (about 20 books; the
first list is the book itself and is skipped; fixture
`tests/fixtures/similar-2792775.html`). Tests: `tests/test_graphql_blocked.py`.

**In flight:** PRs #499 slice, #512 and the similar-books PR. Live proof waits for the next nightly.

**Blocked on:** nothing for the next slices.

**Watch:**
- Still blocked, with these Rails HTML pages (200, no challenge on
  2026-12-06) as candidates: `author_books` (`/author/list/{author_id}`), `get_editions`
  (`/work/editions/{work_id}`), `book_lists` (`/list/book/{work_id}`). The
  `.xml` book page gives the work and author legacy ids and the series URL.
- Filtered, sorted, searched or paged reviews have no route found.
- The live tests for those tools and `test_graphql_config_resolves_live`
  stay red until then.
