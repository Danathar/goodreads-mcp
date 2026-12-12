# Change risk tiers

How to classify a change to this repo, and what each tier requires before
merging. Used by reviewers and agents; complements the
[review rubric](review-rubric.md), which is the *how*, where this is the
*how much*.

Tier is set by **what the change can break**, not by diff size. A one-line
change to a parser is Tier 1; a 300-line docs PR is Tier 3.

## Tier 1 — can break users silently

Changes to how data is fetched or parsed. This is the dangerous tier, because
the failure is invisible to CI: fixtures keep passing while the live site
returns something else.

Covers: `goodreads_mcp/client.py` request construction, retry, or WAF detection; any parser
(`__NEXT_DATA__`/Apollo traversal, the series-page React-props parser, the author-page and editions-page markup parsers, RSS, the `list_shelves` HTML regex); GraphQL
queries or the config-discovery regexes.

**Required:**
- `GOODREADS_LIVE=1 pytest tests/e2e -v` run and passing — **a green offline
  suite is not evidence here**
- An offline fixture test covering the new shape, so the regression is caught
  next time
- Review by someone who can reason about the affected surface

## Tier 2 — can break the build or the contract

Changes to tool signatures, return shapes, pagination, caps, CI, packaging, or
permissions.

Covers: new or changed `@mcp.tool` functions; `_MAX_*` / `_PAGE_SIZE` caps;
`pyproject.toml` / `manifest.json` / `server.json`; `.github/workflows/**`; `.github/policies/**`;
`.github/rulesets/**`; `.claude/settings.json`; `.claude/hooks/**`.

**Required:**
- `pytest -q` passing, coverage gate satisfied, every branch outcome in
  `goodreads_mcp/` taken by a test or carrying the no-branch pragma (see AGENTS.md, Testing)
- Return-shape changes noted in `README.md` and the `server.py` docstring list
- Version bumps applied to `pyproject.toml` **and** `manifest.json` together,
  in the release pull request opened from the branch the `prepare` run pushes,
  or opened by the hive after it runs `scripts/next_version.py --write`, the
  script `prepare` uses to pick the number. The version is CalVer
  (`YYYY.M.PATCH`); merging that pull request is what approves the number,
  and the release workflow tags it and never sets it
- Workflow changes: state what was verified and what couldn't be (a cron
  schedule can't be proven before it fires)
- `.claude/settings.json` or `.claude/hooks/**`: merges after CI passes and
  the hive's reviewer has read the diff; a green suite is not enough on its own
- `.github/rulesets/**` and `.github/CODEOWNERS`: a person merges the change.
  No other path has to be merged by a person
- `.github/rulesets/**`: the file defines the live ruleset that keeps `main`
  behind a pull request. Loosening it and updating the live ruleset from it
  reopens the direct push; see [branch protection](branch-protection.md)
- A new permission, token scope or secret, anything that reads, moves or uses
  a signing key, and a change to `LICENSE` or `LICENSE.MIT`: the owner decides
  first. Everything else in this tier, workflows and policies included, merges
  on CI plus the hive's reviewer, except for the rest of AGENTS.md's "Always ask
  the owner first" list (turning a check off or loosening it, existing secrets,
  repository settings, breaking updates, releases), which still holds

Owner decision 2026-11-23, applied here 2026-12-11: routine changes merge on CI and the hive's review.

### Why the agent boundary needs a review

`.claude/settings.json` is the permission table and `.claude/hooks/guard-bash.py`
is the `PreToolUse` guard that keeps the allow-listed verbs from reaching past
`Read(./.env)`. Together they are the boundary an agent works inside. A wrong
change there does not break the build. It gives an agent unprompted reach, and
CI stays green, because the guard's tests are its own tables in
`tests/test_agent_permissions.py`: one pull request can relax a refusal and drop
the row that pinned it. That is the silent failure Tier 1 exists for, so a
passing suite does not count as review here. Every way past the guard found so
far (#60, #71, #115, #120) was a one-line difference. The review is the hive's
reviewer; a person does not have to merge these changes (owner's decision of
2026-11-23).

## Tier 3 — contained

Docs, comments, agent instruction files, prompts, skills, labels. The
`.claude/` files that run are not instruction files: the permission table and
the hooks are Tier 2 (see above).

Covers: `docs/**`; `README.md`; `CONTRIBUTING.md`; `prompts/**`; `AGENTS.md`;
`CLAUDE.md`; `.github/copilot-instructions.md`; `.cursor/rules/goodreads-mcp.mdc`;
`.claude/README.md`; `.claude/session-summary.md`; `.claude/memory/**`;
`.claude/skills/**`; `.github/ISSUE_TEMPLATE/**`;
`.github/pull_request_template.md`; `.github/labeler.yml`;
`.claude/risk-config.json` (a data file read by tests, not the permission
table or a hook).

**Required:**
- Claims about the code checked against the code. Most findings on this repo's
  docs PRs have been documentation asserting something the source contradicts —
  an over-broad "never parse the DOM" rule, a pagination helper described as
  universal, a metrics command that didn't reproduce its own table.

## Out of scope, any tier

Not a risk tier — a scope boundary. Decline rather than classify:

- Anything requiring auth, cookies, or credentials
- Any write operation against Goodreads
- Anything raising request rate against these unofficial endpoints
- Hardcoding the GraphQL key or endpoint

## Applying this

There's no automated classifier. It's a judgment call made in the PR
description: say which tier and why, so a reviewer can disagree.
[`.claude/risk-config.json`](../.claude/risk-config.json) restates the tiers
(paths, required commands, out-of-scope list) as data for tools to read; it is
input, not a classifier, and where it and this page differ this page wins.
`tests/test_risk_config.py` fails if the two drift. The
[labeler](../.github/labeler.yml) applies path labels (`client`, `server`,
`live-tests`, `ci`) that correlate with tier but don't determine it — a `docs`
label on a PR that also edits a parser doesn't make it Tier 3.
