"""`agent-audit.yml` decides which pull requests an agent wrote, and fails one rule.

It is a `run:` step of `gh` and `jq`, and its selection and its one failing
rule are exactly the parts a later edit can break without any other test
noticing. They were each wrong once in the AIB copy this was modelled on, so
each is pinned here by running the step against a `gh` stub that serves REST-
and `gh pr list`-shaped fixtures:

- **Who counts as an agent.** The Hive app (`app/danathar-atomic-hive`, the
  login `gh pr list` returns) or a signature line naming `agent=`, `backend=`
  and `model=`. Dependabot is also a bot and must not count; a bare `-- hive:`
  or `— hive:` prefix is not a signature. Both prefixes count: the hive writes
  `-- hive:` since 2026-11-18 and wrote `— hive:` before.
- **Pagination.** `gh pr view --json commits,files` stops at 100 without saying
  so, so commits and files come from `gh api --paginate`. The stub serves a
  second page only when `--paginate` is passed, so dropping the flag changes
  the commit count the summary reports.
- **The failing rule.** An agent pull request that touches `.github/rulesets/**`
  or `.github/CODEOWNERS` and was merged by a bot fails (CONTRIBUTING.md, those
  changes "have to be merged by a person"); merged by a human it passes. One
  that touches `.claude/settings.json` or `.claude/hooks/**` is listed in the
  table and passes whoever merged it (#488). A missing signature or
  Signed-off-by trailer is reported, never failed: no document here makes
  either a rule.
- **Refusals.** A window that fills the list cap, and a `since` that is not a
  real `YYYY-MM-DD`, stop the run with exit 2 rather than auditing part of it.
  So does a `gh api` call that fails: an empty page read as "no commits, no
  files" would pass a pull request nobody looked at.

The `gh` stub answers `gh pr list` the way `gh` does, not the way the step
hopes: open pull requests unless `--state merged`, the first 30 unless
`--limit`, and only the fields named in `--json`. A stub that served every
fixture whatever it was asked would keep passing after any of those flags was
dropped. Each rule also has a near miss beside it (a path that only contains
`.claude/hooks/`, a key that only ends in `agent=`, a commit that mentions
Signed-off-by in prose), because a rule tested only on inputs that obviously
match still passes when its anchor is deleted.

The step is sliced out of the workflow by `tests/_workflow_steps.py` and run
under `bash -e`, the shell GitHub uses. The step has no `shell:` key, so it
gets no `pipefail` from the runner and has to set it itself; the tests do not
supply it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil

import pytest

import _workflow_steps

_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _workflow_steps.Workflow(_ROOT / ".github" / "workflows" / "agent-audit.yml")
_STEP = "Audit merged agent pull requests"

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None, reason="the audit step shells out to jq"
)

_HIVE = "app/danathar-atomic-hive"
_SIGNATURE = "— hive: agent=quality backend=claude model=claude-opus-5-5 effort=medium"
# The spelling the hive writes since 2026-11-18 (hive v5.322.0).
_CURRENT = "-- hive: agent=quality backend=claude model=claude-sonnet-5-5 effort=high claude=2.1.327"
_HUMAN = {"login": "Danathar", "is_bot": False}
_APP = {"login": "app/github-actions", "is_bot": True}
_HIVE_MERGER = {"login": _HIVE, "is_bot": True}
_RULESET = ".github/rulesets/main.json"

# Serves what the step asks of `gh`. `gh pr list` returns the fixture list
# (every fixture is a merged pull request) as `gh` would: nothing unless
# `--state merged`, at most `--limit` (default 30), and only the `--json`
# fields; without `--json` it prints a table, which is not JSON.
# `gh api --paginate .../pulls/N/{commits,files}` returns every page file for
# that pull request, as `--jq` would apply per page, and without `--paginate`
# only the first; a `N.<kind>.fail` fixture makes that call fail.
# `gh pr view` is refused: it is the call that truncates.
_GH = r"""
echo "gh $*" >> "$FIXTURES/calls"
if [ "$1 $2" = "pr list" ]; then
  shift 2
  state=open limit=30 fields=
  while [ $# -gt 0 ]; do
    case "$1" in
      --state) state="$2" ;;
      --limit) limit="$2" ;;
      --json) fields="$2" ;;
      --repo|--search) ;;
      *) echo "gh pr list: unexpected argument $1" >&2; exit 64 ;;
    esac
    shift 2
  done
  if [ -z "$fields" ]; then
    echo "Showing pull requests in Danathar/goodreads-mcp"
    exit 0
  fi
  jq --arg state "$state" --argjson limit "$limit" --arg fields "$fields" '
    if $state == "merged" then .[:$limit] else [] end
    | map(with_entries(select(.key as $k | $fields | split(",") | index($k))))
  ' "$FIXTURES/prs.json"
  exit 0
fi
case "$1 $2" in
  "api --paginate") pages=all ;;
  "pr view") echo "gh pr view truncates commits and files at 100" >&2; exit 9 ;;
  *) pages=first ;;
esac
if [ "$1" = api ]; then
  [ "$2" = --paginate ] && shift
  path="$2"
  kind="${path##*/}"; number="${path%/*}"; number="${number##*/}"
  filter=.
  [ "$3" = --jq ] && filter="$4"
  if [ -e "$FIXTURES/$number.$kind.fail" ]; then
    echo "HTTP 502: Bad Gateway (https://api.github.com/$path)" >&2
    exit 1
  fi
  for page in "$FIXTURES/$number.$kind".[0-9]*; do
    jq -r "$filter" "$page"
    [ "$pages" = all ] || break
  done
fi
"""


def _pr(number: int, author: dict, *, body: str = "", merged_by: dict | None = None, title: str = "t",
        base: str = "main"):
    return {
        "number": number,
        "title": title or f"pull request {number}",
        "author": author,
        "mergedAt": "2026-09-20T10:00:00Z",
        "mergedBy": merged_by if merged_by is not None else _HUMAN,
        "body": body,
        "url": f"https://github.com/Danathar/goodreads-mcp/pull/{number}",
        "baseRefName": base,
    }


def _hive(number: int, **kwargs):
    return _pr(number, {"login": _HIVE, "is_bot": True}, body=f"Body\n\n{_SIGNATURE}\n", **kwargs)


def _maintainer(number: int, body: str, **kwargs):
    return _pr(number, {"login": "Danathar", "is_bot": False}, body=body, **kwargs)


def _commit(i: int, *, signed: bool = True, message: str | None = None, parents: int = 1):
    message = message or f"change {i}\n\nwhy\n"
    if signed:
        message += "\nSigned-off-by: quality <quality@hive.kubestellar.io>"
    return {
        "sha": f"{i:040x}",
        "commit": {"message": message},
        "parents": [{"sha": f"{i + p:040x}"} for p in range(parents)],
    }


def _file(name: str | tuple[str, str]) -> dict:
    """A REST file entry; a `(new, old)` pair is a rename, as `previous_filename` reports it."""
    if isinstance(name, tuple):
        return {"filename": name[0], "previous_filename": name[1], "status": "renamed"}
    return {"filename": name, "status": "modified"}


def _fixtures(tmp_path: Path, prs: list[dict], commits: dict[int, list[list[dict]]] | None = None,
              files: dict[int, list[list[str | tuple[str, str]]]] | None = None,
              failing: tuple[int, str] | None = None) -> Path:
    directory = tmp_path / "fixtures"
    directory.mkdir()
    (directory / "prs.json").write_text(json.dumps(prs), encoding="utf-8")
    for pr in prs:
        number = pr["number"]
        for kind, source, default in (
            ("commits", commits, [[_commit(1)]]),
            ("files", files, [["README.md"]]),
        ):
            pages = (source or {}).get(number, default)
            for index, page in enumerate(pages):
                payload = page if kind == "commits" else [_file(name) for name in page]
                (directory / f"{number}.{kind}.{index}").write_text(json.dumps(payload), encoding="utf-8")
    if failing:
        (directory / "{}.{}.fail".format(*failing)).write_text("", encoding="utf-8")
    return directory


def _audit(tmp_path: Path, prs: list[dict], *, since: str = "2026-09-01", **kwargs):
    fixtures = _fixtures(tmp_path, prs, **kwargs)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _workflow_steps.write_stub(stubs, "gh", _GH)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    result = _workflow_steps.run(
        _WORKFLOW.body(_STEP),
        tmp_path,
        path_dirs=[stubs],
        env={
            "GH_TOKEN": "x",
            "REPO": "Danathar/goodreads-mcp",
            "SINCE": since,
            "FIXTURES": str(fixtures),
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    calls = (fixtures / "calls").read_text(encoding="utf-8") if (fixtures / "calls").exists() else ""
    return result, summary.read_text(encoding="utf-8"), calls


def _rows(summary: str) -> list[str]:
    return [line for line in summary.splitlines() if line.startswith("| [#")]


# --------------------------------------------------------------------------
# Who counts as an agent
# --------------------------------------------------------------------------


def test_dependabot_is_a_bot_but_not_an_agent(tmp_path: Path):
    dependabot = _pr(1, {"login": "app/dependabot", "is_bot": True}, body="Bumps actions/checkout")

    result, summary, calls = _audit(tmp_path, [dependabot])

    assert result.returncode == 0, result.stderr
    assert _rows(summary) == []
    assert "0 of the 1 pull requests" in summary
    assert "pulls/1/" not in calls, "an unselected pull request must not be fetched"


def test_a_bot_opened_pull_request_with_a_valid_signature_is_selected_by_the_signature(tmp_path: Path):
    """Not any bot, but the signature is its own way in: someone else's app that signs as Hive is a row."""
    other = _pr(2, {"login": "app/other", "is_bot": True}, body=f"x\n{_SIGNATURE}\n")

    _, summary, _ = _audit(tmp_path, [other])

    assert len(_rows(summary)) == 1


def test_the_hive_app_pull_request_is_selected_and_reported(tmp_path: Path):
    result, summary, _ = _audit(tmp_path, [_hive(3)])

    assert result.returncode == 0, result.stderr
    (row,) = _rows(summary)
    cells = [cell.strip() for cell in row.strip("|").split(" | ")]
    assert cells[0] == "[#3](https://github.com/Danathar/goodreads-mcp/pull/3) t"
    assert cells[1:] == [
        "2026-09-20",
        _HIVE,
        "Danathar",
        "agent=quality backend=claude model=claude-opus-5-5 effort=medium",
        "1",
        "1 of 1",
        "none",
    ]


def test_the_rest_spelling_of_the_apps_login_is_selected_too(tmp_path: Path):
    app = _pr(4, {"login": "danathar-atomic-hive[bot]", "is_bot": True}, body="")

    _, summary, _ = _audit(tmp_path, [app])

    assert len(_rows(summary)) == 1


def test_a_maintainer_pull_request_with_a_valid_signature_is_selected(tmp_path: Path):
    """An omp-backed run pushes under the maintainer's own login; the signature is all there is."""
    result, summary, _ = _audit(tmp_path, [_maintainer(5, f"Body\n\n{_SIGNATURE}\n")])

    assert result.returncode == 0, result.stderr
    assert len(_rows(summary)) == 1
    assert "Danathar | Danathar | agent=quality" in summary


@pytest.mark.parametrize(
    "line",
    [
        "— hive:",
        "— hive: agent=quality",
        "— hive: agent=quality backend=claude",
        "— hive: backend=claude model=x",
        "— hive: agent= backend=claude model=x",
        "see — hive: agent=quality backend=claude model=x",
        "— hive: subagent=quality backend=claude model=x",
        "— hive: agent=quality backend=claude supermodel=x",
        "-- hive:",
        "-- hive: agent=quality backend=claude",
        "-- hive: agent= backend=claude model=x",
        "see -- hive: agent=quality backend=claude model=x",
        "--- hive: agent=quality backend=claude model=x",
        "--hive: agent=quality backend=claude model=x",
        "\u2013 hive: agent=quality backend=claude model=x",
    ],
)
def test_a_bare_or_partial_signature_does_not_select_a_maintainer_pull_request(tmp_path: Path, line: str):
    _, summary, _ = _audit(tmp_path, [_maintainer(6, f"Body\n\n{line}\n")])

    assert _rows(summary) == []


def test_the_current_two_hyphen_signature_counts_like_the_em_dash_one(tmp_path: Path):
    """Since 2026-11-18 the hive writes `-- hive:`; a maintainer pull request is selected by it alone."""
    maintainer = _maintainer(8, f"Body\r\n\r\n{_CURRENT}\r\n")
    app = _pr(9, {"login": _HIVE, "is_bot": True}, body=f"Body\n\n{_CURRENT}\n")

    result, summary, _ = _audit(tmp_path, [maintainer, app])

    assert result.returncode == 0, result.stderr
    rows = _rows(summary)
    assert len(rows) == 2
    assert all("| agent=quality backend=claude model=claude-sonnet-5-5 effort=high claude=2.1.327" in row for row in rows)
    assert "0 without a complete signature line" in summary
    assert "carrying a `-- hive:` or older `— hive:` line naming agent, backend and model" in summary


def test_a_hive_app_pull_request_with_no_valid_signature_is_reported_and_not_failed(tmp_path: Path):
    """No document makes the signature a rule, so its absence is a row, not a red run."""
    pr = _pr(7, {"login": _HIVE, "is_bot": True}, body="— hive:\n")

    result, summary, _ = _audit(tmp_path, [pr])

    assert result.returncode == 0, result.stderr
    assert "| none |" in _rows(summary)[0]
    assert "1 without a complete signature line" in summary


def test_a_commit_without_signed_off_by_is_reported_and_not_failed(tmp_path: Path):
    result, summary, _ = _audit(
        tmp_path, [_hive(8)], commits={8: [[_commit(1), _commit(2, signed=False)]]}
    )

    assert result.returncode == 0, result.stderr
    assert "| 2 | 1 of 2 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


def test_a_merge_from_main_with_no_trailer_is_not_counted_as_unsigned(tmp_path: Path):
    """Updating a branch from main writes a two-parent merge with no trailer.

    docs/multi-agent.md and the "Update branch" button both produce one, and
    what it brings in was counted when it merged to main. The Signed-off
    cell counts only the commits that need a trailer, so the merge is in
    neither side of it.
    """
    merge = _commit(2, signed=False, parents=2,
                    message="Merge remote-tracking branch 'origin/main' into docs/x\n")

    result, summary, _ = _audit(tmp_path, [_hive(19)], commits={19: [[_commit(1), merge]]})

    assert result.returncode == 0, result.stderr
    assert "| 2 | 1 of 1 |" in _rows(summary)[0]
    assert "0 with a commit lacking Signed-off-by" in summary


def test_a_merge_of_the_pull_requests_own_commits_is_still_unsigned(tmp_path: Path):
    """A merge whose parents are both on the pull request did not come from main.

    Merging another unmerged branch writes one; it is the author's own work,
    whatever its headline says, so it still needs a trailer.
    """
    merge = _commit(3, signed=False, message="Merge branch 'main' into docs/x\n")
    merge["parents"] = [{"sha": f"{1:040x}"}, {"sha": f"{2:040x}"}]

    _, summary, _ = _audit(tmp_path, [_hive(21)], commits={21: [[_commit(1), _commit(2), merge]]})

    assert "| 3 | 2 of 3 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


def test_a_merge_made_before_the_branch_had_a_commit_of_its_own_is_still_unsigned(tmp_path: Path):
    """A branch whose first act is `git merge --no-ff` of another unmerged branch.

    The first parent is the main commit the branch started from, so one
    parent is outside the pull request, but what the merge brought in is the
    other branch, whose commits are on the pull request.
    """
    merge = _commit(2, signed=False, message="Merge branch 'main' into docs/x\n")
    merge["parents"] = [{"sha": f"{90:040x}"}, {"sha": f"{1:040x}"}]

    _, summary, _ = _audit(tmp_path, [_hive(22)], commits={22: [[_commit(1), merge]]})

    assert "| 2 | 1 of 2 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


@pytest.mark.parametrize(
    "order",
    [(2, 90, 1), (2, 1, 90)],
    ids=["branch-last", "main-last"],
)
def test_a_merge_of_main_and_another_branch_at_once_is_still_unsigned(tmp_path: Path, order: tuple):
    """An octopus merge brings in main and an unmerged branch together.

    Git lists the merged-in heads in the order they were named, so main can
    come last as easily as first. Every parent after the first is checked,
    not just the last one.
    """
    merge = _commit(3, signed=False, message="Merge main into docs/x\n")
    merge["parents"] = [{"sha": f"{i:040x}"} for i in order]

    _, summary, _ = _audit(tmp_path, [_hive(23)], commits={23: [[_commit(1), _commit(2), merge]]})

    assert "| 3 | 2 of 3 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


@pytest.mark.parametrize("base", ["release", "maintenance", "main-old"])
def test_a_merge_on_a_pull_request_into_another_branch_is_still_unsigned(tmp_path: Path, base: str):
    """Outside the pull request is then that branch, which nothing audits.

    The base must be exactly main: a branch whose name only starts with or
    contains "main" is still another branch.
    """
    merge = _commit(2, signed=False, message="Merge branch 'main' into docs/x\n")
    merge["parents"] = [{"sha": f"{1:040x}"}, {"sha": f"{90:040x}"}]

    _, summary, _ = _audit(tmp_path, [_hive(24, base=base)], commits={24: [[_commit(1), merge]]})

    assert "| 2 | 1 of 2 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


def test_a_one_parent_commit_titled_like_a_merge_is_still_unsigned(tmp_path: Path):
    """The parent count decides, not the headline."""
    lookalike = _commit(2, signed=False, message="Merge branch 'main' into docs/x\n")

    _, summary, _ = _audit(tmp_path, [_hive(20)], commits={20: [[_commit(1), lookalike]]})

    assert "| 2 | 1 of 2 |" in _rows(summary)[0]
    assert "1 with a commit lacking Signed-off-by" in summary


def test_a_commit_that_mentions_signed_off_by_in_prose_is_still_unsigned(tmp_path: Path):
    """The trailer starts a line; a sentence that names it is not one."""
    prose = {"sha": f"{1:040x}", "commit": {"message": "change\n\nNot Signed-off-by: anyone yet\n"}}

    _, summary, _ = _audit(tmp_path, [_hive(18)], commits={18: [[prose]]})

    assert "| 1 | 0 of 1 |" in _rows(summary)[0]


def test_a_pipe_in_a_title_does_not_add_a_column(tmp_path: Path):
    _, summary, _ = _audit(tmp_path, [_hive(19, title="guard | hooks")])

    (row,) = _rows(summary)
    assert "guard \\| hooks" in row
    assert len(row.replace("\\|", "").strip("|").split("|")) == 8


def test_the_report_goes_to_the_run_log_as_well_as_the_summary(tmp_path: Path):
    result, summary, _ = _audit(tmp_path, [_hive(20)])

    assert summary.startswith("### Agent audit trail")
    assert summary.strip() in result.stdout


# --------------------------------------------------------------------------
# Pagination
# --------------------------------------------------------------------------


def test_commits_and_files_are_read_past_the_first_hundred(tmp_path: Path):
    commits = [_commit(i) for i in range(150)]
    names = [f"docs/f{i}.md" for i in range(120)] + [".claude/hooks/x"]
    result, summary, calls = _audit(
        tmp_path,
        [_hive(9)],
        commits={9: [commits[:100], commits[100:]]},
        files={9: [names[:100], names[100:]]},
    )

    assert result.returncode == 0, result.stderr
    assert "| 150 | 150 of 150 | `.claude/hooks/x` |" in _rows(summary)[0], "the hook on file 121 was missed"
    assert "gh api --paginate repos/Danathar/goodreads-mcp/pulls/9/commits" in calls
    assert "gh api --paginate repos/Danathar/goodreads-mcp/pulls/9/files" in calls
    assert "gh pr view" not in calls


def test_a_pull_request_that_fills_the_rest_commit_cap_is_refused(tmp_path: Path):
    """GET /pulls/{n}/commits holds at most 250; a pull request at the cap is not fully read."""
    commits = [_commit(i) for i in range(250)]

    result, _, _ = _audit(tmp_path, [_hive(10)], commits={10: [commits[:100], commits[100:200], commits[200:]]})

    assert result.returncode == 2
    assert "#10 reached the REST list cap" in result.stdout


def test_a_pull_request_that_fills_the_rest_file_cap_is_refused(tmp_path: Path):
    """GET /pulls/{n}/files holds at most 3000; a pull request at the cap is not fully read."""
    names = [f"docs/f{i}.md" for i in range(3000)]

    result, _, _ = _audit(tmp_path, [_hive(21)], files={21: [names[i:i + 100] for i in range(0, 3000, 100)]})

    assert result.returncode == 2
    assert "#21 reached the REST list cap" in result.stdout


@pytest.mark.parametrize("kind", ["commits", "files"])
def test_a_failed_api_call_stops_the_run_instead_of_reading_as_empty(tmp_path: Path, kind: str):
    """Without `pipefail` the `jq -s` after it turns a failed fetch into `[]`, a clean row."""
    result, summary, _ = _audit(
        tmp_path, [_hive(22, merged_by=_APP)], files={22: [[_RULESET]]}, failing=(22, kind)
    )

    assert result.returncode != 0
    assert "HTTP 502" in result.stderr
    assert summary == "", "a failed fetch was reported as a pull request with nothing in it"


# --------------------------------------------------------------------------
# The one rule that fails the run, and the boundary column beside it
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path", [_RULESET, ".github/CODEOWNERS"])
def test_an_agent_pull_request_touching_a_person_only_path_merged_by_a_bot_fails(tmp_path: Path, path: str):
    pr = _hive(11, merged_by=_APP)

    result, summary, _ = _audit(tmp_path, [pr], files={11: [[path]]})

    assert result.returncode == 1
    assert f"#11: touches `{path}` and was merged by app/github-actions" in summary
    assert "broke the human-merge rule for .github/rulesets/** or .github/CODEOWNERS" in result.stdout


@pytest.mark.parametrize("path", [".claude/settings.json", ".claude/hooks/guard-bash.py"])
def test_an_agent_boundary_change_merged_by_the_hive_app_is_listed_and_passes(tmp_path: Path, path: str):
    """The owner's decision of 2026-11-23: these merge after CI and the hive's review (#488)."""
    pr = _hive(27, merged_by=_HIVE_MERGER)

    result, summary, _ = _audit(tmp_path, [pr], files={27: [[path]]})

    assert result.returncode == 0, (result.stderr, summary)
    assert _rows(summary)[0].endswith(f"| `{path}` |")
    assert "Findings" not in summary
    assert "that touched `.github/rulesets/**` or `.github/CODEOWNERS` was merged by a bot." in summary


def test_a_finding_names_only_the_person_only_paths(tmp_path: Path):
    pr = _hive(28, merged_by=_HIVE_MERGER)

    result, summary, _ = _audit(tmp_path, [pr], files={28: [[".claude/hooks/x", _RULESET]]})

    assert result.returncode == 1
    assert f"#28: touches `{_RULESET}` and was merged by {_HIVE}" in summary


def test_the_same_pull_request_merged_by_a_human_passes(tmp_path: Path):
    pr = _hive(12, merged_by=_HUMAN)

    result, summary, _ = _audit(tmp_path, [pr], files={12: [[_RULESET]]})

    assert result.returncode == 0, result.stderr
    assert "Findings" not in summary


@pytest.mark.parametrize("merged_by", [{"login": "someone[bot]", "is_bot": False}, {"login": "x", "is_bot": True}])
def test_a_bot_is_recognised_by_its_login_or_by_the_flag(tmp_path: Path, merged_by: dict):
    result, _, _ = _audit(tmp_path, [_hive(13, merged_by=merged_by)], files={13: [[_RULESET]]})

    assert result.returncode == 1


def test_an_unknown_merger_is_not_taken_for_a_human(tmp_path: Path):
    pr = _hive(14)
    pr["mergedBy"] = None

    result, summary, _ = _audit(tmp_path, [pr], files={14: [[_RULESET]]})

    assert result.returncode == 1
    assert "merged by unknown" in summary


def test_a_rename_out_of_the_rulesets_counts_as_touching_them(tmp_path: Path):
    """Moving the ruleset away removes it; the old path is what a person has to merge."""
    pr = _hive(23, merged_by=_APP)

    result, summary, _ = _audit(tmp_path, [pr], files={23: [[("docs/main.json", _RULESET)]]})

    assert result.returncode == 1
    assert f"#23: touches `{_RULESET}`" in summary


def test_a_rename_out_of_the_hooks_is_still_listed(tmp_path: Path):
    """Moving the guard away removes it; the old path is what was on the boundary."""
    pr = _hive(29, merged_by=_APP)

    result, summary, _ = _audit(tmp_path, [pr], files={29: [[("tools/guard-bash.py", ".claude/hooks/guard-bash.py")]]})

    assert result.returncode == 0, result.stderr
    assert _rows(summary)[0].endswith("| `.claude/hooks/guard-bash.py` |")


def test_an_app_login_is_a_bot_even_without_the_flag(tmp_path: Path):
    result, _, _ = _audit(
        tmp_path, [_hive(24, merged_by={"login": "app/merge-bot", "is_bot": False})],
        files={24: [[_RULESET]]},
    )

    assert result.returncode == 1


@pytest.mark.parametrize(
    "path",
    [
        "docs/.github/CODEOWNERS",
        "tests/fixtures/.github/rulesets/main.json",
        ".github/CODEOWNERS.md",
        ".github/rulesets-old/main.json",
        ".github/rulesets.json",
        "CODEOWNERS",
        ".github/workflows/ci.yml",
    ],
)
def test_a_path_that_only_resembles_a_person_only_path_passes(tmp_path: Path, path: str):
    result, summary, _ = _audit(tmp_path, [_hive(30, merged_by=_APP)], files={30: [[path]]})

    assert result.returncode == 0, (result.stderr, summary)


@pytest.mark.parametrize(
    "path",
    [
        "docs/.claude/hooks/x",
        "tests/fixtures/.claude/settings.json",
        ".claude/settings.json.orig",
        ".claude/settings.local.json",
        ".claude/hooks-old/x",
    ],
)
def test_a_path_that_only_resembles_the_boundary_is_not_on_it(tmp_path: Path, path: str):
    result, summary, _ = _audit(tmp_path, [_hive(25, merged_by=_APP)], files={25: [[path]]})

    assert result.returncode == 0, (result.stderr, summary)
    assert _rows(summary)[0].endswith("| none |")


def test_a_bot_merge_that_touches_nothing_on_the_boundary_passes(tmp_path: Path):
    result, _, _ = _audit(tmp_path, [_hive(15, merged_by=_APP)], files={15: [["tests/x.py", ".claude/skills/a/SKILL.md"]]})

    assert result.returncode == 0, result.stderr


def test_only_agent_pull_requests_can_trip_the_rule(tmp_path: Path):
    """A maintainer PR with no signature, bot-merged, touching the hooks is not this audit's business."""
    pr = _maintainer(16, "no signature", merged_by=_APP)

    result, _, _ = _audit(tmp_path, [pr], files={16: [[_RULESET]]})

    assert result.returncode == 0, result.stderr


# --------------------------------------------------------------------------
# Refusals
# --------------------------------------------------------------------------


def test_a_window_that_fills_the_list_cap_is_refused(tmp_path: Path):
    prs = [_pr(n, {"login": "Danathar", "is_bot": False}) for n in range(1, 501)]

    result, summary, calls = _audit(tmp_path, prs)

    assert result.returncode == 2
    assert "500 pull requests merged since 2026-09-01 reached the 500 cap" in result.stdout
    assert summary == ""
    assert "gh api" not in calls


@pytest.mark.parametrize("since", ["yesterday", "2026-9-1", "2026-13-45", "2026-09-01T00:00", "2026-02-30"])
def test_a_since_that_is_not_a_real_date_is_refused_before_anything_is_fetched(tmp_path: Path, since: str):
    result, _, calls = _audit(tmp_path, [_hive(17)], since=since)

    assert result.returncode == 2
    assert "since must be" in result.stdout
    assert calls == ""


def test_a_blank_since_defaults_to_the_last_31_days_and_is_passed_to_the_search(tmp_path: Path):
    before = datetime.now(timezone.utc)
    result, summary, calls = _audit(tmp_path, [], since="")

    after = datetime.now(timezone.utc)

    assert result.returncode == 0, result.stderr
    expected = {(moment - timedelta(days=31)).date().isoformat() for moment in (before, after)}
    (searched,) = [line.split("--search merged:>=")[1].split()[0] for line in calls.splitlines() if "--search" in line]
    assert searched in expected
    assert f"merged since {searched}" in summary


def test_the_list_asks_gh_for_merged_pull_requests_up_to_the_cap(tmp_path: Path):
    """`gh pr list` lists open pull requests, 30 of them, unless told otherwise."""
    _, _, calls = _audit(tmp_path, [_hive(26)])

    (call,) = [line for line in calls.splitlines() if line.startswith("gh pr list")]
    assert " --state merged " in call
    assert " --limit 500 " in call


# --------------------------------------------------------------------------
# The workflow around the step
# --------------------------------------------------------------------------


def test_the_workflow_reads_pull_requests_and_runs_no_action_and_no_expression_in_the_script():
    """No checkout, no third-party code, and no `${{ }}` inside `run:` (inputs go through `env:`)."""
    text = _WORKFLOW.text
    assert "uses:" not in text
    assert "${{" not in (_WORKFLOW.step(_STEP).run or "")
    assert _WORKFLOW.step(_STEP).env["SINCE"] == "${{ inputs.since }}"
    assert "\npermissions:\n  contents: read\n  pull-requests: read\n" in text
    assert "schedule:" in text and "workflow_dispatch:" in text
