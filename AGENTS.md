# AGENTS.md

Guidance for AI coding agents working in this repo. Other agent config files
(`CLAUDE.md`, `.github/copilot-instructions.md`, `.cursor/rules/`) point here —
edit this file, not the copies.

## Start and end of a session

**Read [`.claude/session-summary.md`](.claude/session-summary.md) first.** It
carries the state of play — what landed, what's in flight, what's blocked —
that would otherwise have to be rediscovered. **Overwrite it before you
finish**, so the next session starts where this one stopped.

Three layers, don't mix them up:

| file | holds | lifetime |
|---|---|---|
| `AGENTS.md` (this file) | standing rules | durable |
| [`.claude/memory/corrections.md`](.claude/memory/corrections.md) | things learned by getting them wrong | append-only |
| [`.claude/session-summary.md`](.claude/session-summary.md) | current state | overwritten each session |

## What this is

A read-only MCP server exposing public Goodreads data. Goodreads has had no
public API since Dec 2020, so every tool rides an unofficial read surface.

`goodreads_mcp/client.py` — HTTP, retry, WAF detection, GraphQL config
`goodreads_mcp/server.py` — the 12 `@mcp.tool` functions
`goodreads_mcp/config.py` — optional `GOODREADS_USER_ID` only

## Hard constraints

**Read-only, unauthenticated.** No login, no cookies, no writes, no
credentials. Tools are annotated `@mcp.tool(annotations=_READ_ONLY)`. Changes
that add write operations or require credentials are out of scope — say so
rather than implementing them.

**Be a polite guest.** These endpoints are unofficial. Keep the single shared
client and its session, keep exponential backoff on 429/503 (never shorter
than the response's `Retry-After`, and no retry when it asks for more than
`client.MAX_RETRY_AFTER`), keep the browser-faithful headers. Don't add concurrency that multiplies request rate.
Tool calls run in worker threads so the server can answer pings mid-call
(`OffLoopFastMCP` in `server.py`, #92); `client.MAX_IN_FLIGHT` is what keeps
parallel calls from becoming parallel load. Raise it only with a reason.

## Findings about the Bash guard hook: what is in scope

The Bash guard (`.claude/hooks/guard-bash.py`) catches **mistakes by an agent
that is following these rules**. It covers only the commands
`.claude/settings.json` allows without a prompt (`pytest`, `git status`,
`git diff`, `git log`): it refuses the arguments, redirections, assignments and
wrappers that make them run outside code or read or write files past the deny
rules. Every other command is left to the permission rules. The guard is not a
sandbox against an agent that is trying to get around it. A shell can spell a
command in endless ways, and a reader in a hook cannot keep up with all of
them. Do not file, and do not fix unprompted, findings of this kind:

- **Disguised spellings.** A blocked command gets through only when its name
  or arguments are written in a form nobody types in ordinary work: quote
  marks inside a word (`g"i"t`), brace, wildcard or extended-glob names
  (`{git,}`, `g?t`, `g@(i)t`), backslash-newline splits, `$'...'` escapes,
  variables or command substitution that build the name, or the same tricks
  inside a command string handed to another shell or wrapper program.

These are still in scope. File them as usual:

- **The hook fails open.** It crashes, times out, or is missing a tool, and
  the command runs unchecked.
- **An ordinary spelling gets through.** The command is written the way an
  agent would type it doing normal work: the plain name, its full path
  (`/usr/bin/git`), a documented short option or alias (`pytest -p NAME`), or
  the plain command behind a wrapper program (`timeout`, `xargs`, `flock`,
  `watch`). Wrapped commands stay in scope under the ruling on
  Danathar/atomic-image-builder#772.
- **A regression.** A case the hook's tests already cover stops being
  refused.
- **The hook blocks normal work it should allow.**

This is a standing ruling, not a gap to report: an agent that has to disguise
a command to run it is already breaking the rules in this file.

## The data surfaces

In rough order of robustness:

1. **Search autocomplete** — `/book/auto_complete?format=json&q=...`
2. **Embedded page JSON** — book pages are Next.js; `__NEXT_DATA__` carries
   the full Apollo state. **On these pages, parse the blob, never the markup.**
3. **AppSync GraphQL** — the discovery and review tools. Since Dec 2026
   Goodreads answers its POSTs with the WAF challenge (#499): `graphql()`
   raises `GraphQLBlocked`. The challenge is intermittent, so the client
   keeps no block window: every call tries GraphQL itself. `get_reviews` (unfiltered),
   `popular_books` (first chart page) and `series_books` (standalone check)
   fall back to page `__NEXT_DATA__`, and `series_books` for a book in a
   series, `similar_books`, `author_books`, `get_editions` and `book_lists`
   read their Rails pages (item 4, #505); the other GraphQL tools raise it. A
   challenge on a later page of a walk is one rule for every paginated tool
   (#514): the items already read stand, `has_more` is true and the result
   carries a `note`.
   `_paginated_graphql_edges` applies it; `series_books` alone reads its
   series page instead, since that page covers the whole `limit`, and keeps
   the items already read only if that page cannot be read. A new page
   route starts from `_book_ids_or_page`. The live tests for the cases with
   no route (filtered, sorted, searched or later-page reviews, `popular_books`
   past the first chart page, and `test_graphql_config_resolves_live`) are
   expected failures on `GraphQLBlocked` alone, by owner decision on #499;
   do not mark any other test that way without a new one.
   The same holds for the three page-route tests `test_author_books_live`,
   `test_get_editions_live` and `test_list_shelves_live`, expected failures on
   `WAFChallenge` alone by owner decision on #548.
4. **Scraped HTML** — `list_shelves` only, and explicitly best-effort: it
   regexes `shelf=` and `tag=` params out of the public profile page
   `/user/show/{uid}` (the review-list page `/review/list/{uid}` went
   login-only in Sep 2026, #91). There's no structured equivalent for shelf
   *names*, which is why this one exists. Don't extend this approach to
   anything that has a surface above it. (`get_shelf` also fetches that page,
   only when page 1 of the feed is empty, and only to look for the
   private-profile marker; it parses nothing out of it, #358.)
   **One exception, for the GraphQL block (#499, #505):** a GraphQL tool
   whose data no surface above still serves may read its ordinary Rails
   page. Read the JSON the page embeds (the `data-react-props` of its React
   components), never the markup, and build each route against a real copy
   of the page saved under `tests/fixtures/`, one PR per tool. The result
   carries a `note` when it has fewer fields or items than GraphQL gives,
   and `has_more` stays honest. `series_books` reads `/series/{id}` this
   way, and `similar_books` reads `/book/similar/{work_id}` (the first
   `SimilarBooksList` is the book itself, so it is skipped).
   **Markup exception, for three tools only (owner decision on #505):**
   `author_books`, `get_editions` and `book_lists` may read the markup of
   `/author/list/{author_id}`, `/work/editions/{work_id}` and
   `/list/book/{book_id}` (the book id, not the work id). As fetched on
   2026-12-08 those pages embed no React props for their items, only markup.
   The same rules hold: GraphQL first, the page only on `GraphQLBlocked`, a
   saved real page under `tests/fixtures/`, one PR per tool, a `note`, an
   honest `has_more`, and a `ValueError` when the page has no list, so a
   changed layout never reads as an empty result. No other tool and no
   other page reads markup under this exception. `author_books` reads
   `/author/list/{author_id}?per_page={limit}` and `get_editions` reads
   `/work/editions/{work_id}?per_page={limit}` this way, one request per
   call; `book_lists` reads `/list/book/{book_id}` the same way, one
   request per call (that page ignores `per_page` and shows 30 lists).
5. **Shelf RSS** — `/review/list_rss/{user_id}?shelf=...`, structured XML.
   It was the most robust surface until Oct 2026, when Goodreads began
   answering it with 404 for every user id (#421). `get_shelf` still calls it
   and raises `ShelfFeedUnavailable` on the 404, so it works again by itself
   if the feed comes back. Build nothing new on it.

## Two things that will bite you

**The WAF.** Book HTML pages sit behind an AWS WAF JS challenge that returns
HTTP 202 with a body only a real browser can solve — so `raise_for_status()`
won't catch it. `get_book` routes around it via the `.xml`-suffixed page. If
you add a tool that fetches a book page, use `.xml`. The client detects
challenge bodies and raises `WAFChallenge` loudly rather than feeding
challenge markup to a parser; keep it that way.

**GraphQL config is resolved at runtime, deliberately.** The anonymous API key
comes from page-level `__NEXT_DATA__` and the endpoint from the `_app` JS
bundle (`client.graphql_config`), so key and endpoint rotations self-heal.
The page is the first of `CONFIG_DISCOVERY_PATHS` that yields both; the
`.xml` book page is the fallback when `/giveaway` fails.
Never hardcode either. A 401/403 triggers one forced re-discovery and retry.

## Conventions

- GraphQL discovery tools page in batches of 20 (`_DISCOVERY_PAGE_SIZE`), cap
  `limit` at 100 (`_MAX_DISCOVERY`), and return `returned` / `has_more`. Use
  `_paginated_graphql_edges` rather than writing new pagination. `popular_books`
  and `compare_books` have their own tighter caps — check the constants near
  the top of `server.py` before assuming.
- Every result carries a source `url` so the model can cite it — see
  `SERVER_INSTRUCTIONS` in `server.py`. New tools should return `url` fields too.
- Partial GraphQL success is tolerated below a root field (a deleted
  sub-resource resolves to null). A failed root field is not partial success:
  AppSync answers it with HTTP 200, the root field null and an error on its
  path, and `graphql()` raises `GraphQLError` for it as for a missing `data`.
  Null list items (an edge, a node, a series membership) are skipped, not
  counted.
- `pyproject.toml` and `manifest.json` versions must match — release CI fails
  if they drift. `server.json`, the MCP registry listing, is not a third copy:
  it carries the placeholder `0.0.0`, and the `publish-registry` job writes
  the released number into a copy at publish time. Its `name` must match the
  `mcp-name:` comment in `README.md`, which the registry reads off PyPI.
- `pyproject.toml` is the only dependency list. The released `.mcpb` ships no
  packages: `manifest.json` launches with `uv run --directory ${__dirname}`,
  and the host resolves the bundled `pyproject.toml` on the user's machine.
  Don't vendor anything into the tree `mcpb pack` reads — a compiled module
  is built for one platform and Python, and release CI fails on one while the
  manifest declares several platforms (#89). Don't set `PYTHONPATH` in the
  manifest either; there is no portable list separator for it (#90).

## Writing issues, PRs and comments

A person who was not in your head will read what you write. Write for them.

- **Start with a plain summary**: two or three short sentences saying what
  changed (or what is wrong), why it matters, and what the reader should look
  at or do. Someone who reads only that should still get the point.
- In a PR, put the rest under the pull request template's headings.
- Short sentences. One idea per bullet. No nested dash-clauses.
- Use this project's own words. If you coin a term, define it the first time
  you use it.
- Tell the reader what they can check themselves: the command to run, the file
  to open, the number to compare.
- Keep the body under about 300 words. Long evidence (mutation lists, full test
  output, logs) goes in a collapsed `<details>` block.
- Issues: state the problem as a user would see it, then the evidence, then the
  proposed fix. The title says what is wrong, not what kind of finding it is;
  keep any prefix the tooling requires.

## Testing

```bash
pytest -q                                  # offline, fixture-based; what CI runs
GOODREADS_LIVE=1 pytest tests/e2e -v       # live, hits real Goodreads
```

CI enforces `--cov-fail-under=55` on `goodreads_mcp`.

CI also fails when any branch outcome in `goodreads_mcp/` is taken by no test
(`scripts/check_branch_coverage.py`), so `pytest -q` can pass and CI still
fail. Add a test for each one, or mark one that cannot be taken with
`# pragma: no branch`. The Bash guard refuses the JSON report the script reads,
so a Claude session leaves that checklist box unticked and relies on CI.

**If you change parsing logic, run the live suite.** Offline tests use
fixtures and by construction cannot catch a Goodreads markup change — which is
this project's most common real failure.

The offline GraphQL fake in `tests/test_offline_tool_bodies.py` answers with
only the fields each `_Q_*` query selects (`tests/_graphql_selection.py`), so a
field removed from a query, or never added to it, fails offline. A field that
Goodreads stops serving still needs the live suite.

## Owner's standing decisions

The owner has already decided the cases below. Do not park them on
`stage/045-needs-decision` and do not ask the owner again. Decide, write
`Decision taken by hive: per AGENTS.md "Owner's standing decisions" (<case>)`
in the issue or PR body, and do the work. Risk tiers, review and merge rules
still apply to the pull request; this section only removes the question.

- **Adding or widening a check.** A gate proposal, or a gap in an existing
  check, where the change only adds a check or makes an existing one catch
  more (a policy pattern, a test, a lint rule, a read-only CI step). It must
  need no new permission, secret or token scope. Take your own
  recommendation. Between options, pick the stricter one that still passes
  the current tree, and fix any existing hits in the same PR.
  This holds even when the narrower behavior is written down or pinned by a
  test (a README sentence, a code comment, a "passes by design" test row, a
  note such as "a human edits this file"): turning a documented pass into a
  hit is widening, not overturning an owner decision. Only adding an
  allow-list entry or exception, removing a rule, or narrowing a match is
  loosening.
- **Repeating an earlier decision.** A change the owner already approved in
  another `Danathar/*` repository: the same check, the same workflow fix, the
  same signature or record-line rollout. It is approved here too. Link the
  earlier issue or PR.
- **Routine updates.** Patch and minor updates of GitHub Actions and
  dependencies, digest and SHA pin updates included, with green CI.
  A major update counts too when another `Danathar/*` repository already
  runs the same version (the same release, or the same pinned SHA) on its
  default branch with green CI and this repository's CI is green on it.
  Name that repository and file in the pull request.
- **Fixing a red scheduled run.** When a scheduled or nightly run fails and
  the cause is in this repository (a script, a test, a pin, a timeout), fix
  it. File for the owner only when the fix needs something in the list below.
- **Narrowing a check so a fix can land.** A bug fix that cannot land without
  narrowing an existing check (a test, a policy pattern, a lint rule): changing
  the check's own condition (a pattern, match or threshold) so it stops refusing
  what the fix needs, without naming that input. The narrowed check must still
  refuse everything else it refused before, a test must show it still refuses
  the rest, and the hive's review must approve. A change that names one file,
  path, ID, string or test case to skip is an exception, not narrowing. Say in
  the pull request what was narrowed and why. This does not cover a check that
  guards secrets, signing keys, permissions, the agents' own safety rules (the
  command-refusal list, hooks, `.claude/settings.json`), or anything this file
  or the security docs say must not be loosened or weakened (a hard rule, a
  fail-safe, the image's security model). Nor does it cover turning a check off
  or adding an exception or allow-list entry: those still go to the owner.
- **Waiting for the next scheduled run.** When the fix for a failing
  scheduled or nightly run has merged and only the next scheduled run can
  show it works, leave the issue open for that run. Do not ask the owner to
  run the workflow by hand or to approve the wait. When the run passes,
  close the issue with a link to the green run, unless the workflow already
  closed it. If the run fails again, keep working the same issue.
- **Version bump for a scheduled release.** When user-facing fixes have
  merged since the last release and CI on the default branch is green, get
  the version-bump pull request opened before the monthly release run and
  let it merge like any other pull request, so the release publishes on its
  own. The version is picked by `scripts/next_version.py`, the rule the
  `prepare` run of the release workflow also uses: open the pull request with
  it as `docs/ai-ops-runbook.md` ("A version-bump pull request without
  `prepare`") describes. A major version, a breaking change, or anything
  about licensing still goes to the owner.
- **Who merges what (decided 2026-11-23).** A person merges only
  `.github/rulesets/**` and `.github/CODEOWNERS`. Agent-guard changes
  (`.claude/settings.json`, `.claude/hooks/**`) merge on green CI plus the
  hive's reviewer, with no hand merge. This settles who merges; the list of
  things to ask first, below, still holds.

Always ask the owner first for:

- signing keys, and anything that reads, moves or rotates a secret;
- a new permission, token scope, secret or repository setting;
- turning a check off, loosening it (except "Narrowing a check so a fix can
  land" above), or adding an exception or allow-list entry to one;
- upstream syncs or updates that are a major release or marked breaking
  (`!`), except a major update another repository already runs (see
  "Routine updates");
- publishing a release outside the monthly schedule, and anything about
  licensing.
