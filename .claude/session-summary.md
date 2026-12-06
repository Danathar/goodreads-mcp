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

## 2026-12-06 - GraphQL browser challenge (#499), first slice

**Done (PR open):** `graphql()` raises `GraphQLBlocked` (a `WAFChallenge`)
when AppSync answers with the challenge, and keeps no block window (the
challenge is intermittent; each call tries GraphQL). Fallbacks to page `__NEXT_DATA__`:
`get_reviews` with no filter, sort or search reads the 30 reviews the `.xml`
book page embeds; `popular_books` reads the ~15 entries the chart page
embeds; `series_books` reads the book page to tell a standalone book. Both
fallbacks add a `note`. Tests: `tests/test_graphql_blocked.py`.

**In flight:** that PR. Live proof waits for the next nightly.

**Blocked on:** nothing for the next slices.

**Watch:**
- These Rails HTML pages answered 200 with no challenge on 2026-12-06 and
  are the candidates for the remaining tools: `/book/similar/{work_id}`,
  `/author/list/{author_id}`, `/series/{series_id}`, `/work/editions/{work_id}`,
  `/list/book/{work_id}`. The `.xml` book page gives the work and author
  legacy ids and the series URL.
- Filtered, sorted, searched or paged reviews have no route found.
- The live tests for those tools and `test_graphql_config_resolves_live`
  stay red until then.
