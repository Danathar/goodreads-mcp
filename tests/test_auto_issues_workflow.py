"""`auto-issues.yml` is what tells anyone that `main` went red; pin what it does.

`release.yml` refuses to release a commit whose `test` check is not green, and
before this workflow nothing announced that main had gone red. The workflow is
one `run:` body that files or updates a single tracking issue when `CI` fails on
a push to main. Three ways it can go wrong without any test noticing, since the
coverage gate measures `goodreads_mcp` only:

- **It is disconnected.** `workflows: [CI]` is the `name:` of `ci.yml` by
  convention only. Rename CI and the trigger never fires again; nothing fails.
  The trigger, the job's `if:` (failure, push) and the branch filter are pinned
  here, and the trigger name is joined to the name `ci.yml` actually declares.
- **It reports into the wrong issue.** The lookup finds the open tracking issue
  by *listing* open issues and matching the exact title and the Actions bot as
  author. `gh issue list --search "<title> in:title"` is a word match against an
  index that lags, so it would comment on an unrelated issue, or on one anyone
  opened with the same title, or open duplicates (#279, the same defect in the
  nightly). These tests run the step's shell against a `gh` stub whose `issue
  list` really applies the step's `--jq` filter to a fixture, so the filter is
  exercised and not just spelled.
- **A commit message becomes code.** The head commit's message is whatever its
  author wrote. It must reach the shell as an environment variable; a `${{ }}`
  inside `run:` would paste it into the script. The step is run with a message
  full of shell syntax to show it stays text.

The runner and reader are `tests/_workflow_steps.py`, shared with
`test_nightly_compliance_workflow.py`: the body is sliced out by indentation and
handed to `bash --noprofile --norc -e`, the shell GitHub uses when no `shell:`
is set.

`workflow_run` only fires from the default branch, so none of this can be
exercised end to end until the workflow is merged; the tests below are the part
that can be checked before that.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil

import pytest

import _workflow_steps

_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOWS = _ROOT / ".github" / "workflows"
_AUTO = _WORKFLOWS / "auto-issues.yml"
_CI = _WORKFLOWS / "ci.yml"

_STEP = "Open or update the CI-failure issue"
_SCHEDULED_STEP = "Open or update the scheduled-failure issue"
_TITLE = "CI failing on main"
_BOT_LOGINS = _workflow_steps.ACTIONS_BOT_LOGINS

_WORKFLOW = _workflow_steps.Workflow(_AUTO)
_write_stub = _workflow_steps.write_stub
_recorder = _workflow_steps.recorder
_argv = _workflow_steps.argv
_run = _workflow_steps.run

needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="the stub applies the step's --jq filter with jq")

_ENV = {
    "GH_TOKEN": "x",
    "GH_REPO": "Danathar/goodreads-mcp",
    "TITLE": _TITLE,
    "HEAD_SHA": "0123456789abcdef0123456789abcdef01234567",
    "RUN_URL": "https://github.com/Danathar/goodreads-mcp/actions/runs/12345",
    "COMMIT_MESSAGE": "fix: a thing\n\nlonger explanation\non two lines",
}

_issue = _workflow_steps.issue


def _report(tmp_path: Path, issues: list[dict], **env: str):
    """Run the step with `issues` as the repo's open issues; return (result, gh calls)."""
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    log = tmp_path / "argv"
    fixture = tmp_path / "issues.json"
    fixture.write_text(json.dumps(issues), encoding="utf-8")
    _write_stub(stubs, "gh", _recorder(log) + _workflow_steps.GH_ISSUE_LIST)
    _write_stub(stubs, "date", _recorder(tmp_path / "date-argv") + 'echo "2026-01-02"\n')

    body = _WORKFLOW.body(_STEP)
    result = _run(
        body, tmp_path, path_dirs=[stubs], env={**_ENV, "FIXTURE": str(fixture), **env}
    )
    return result, [record[1:] for record in _argv(log)]


def _flag(call: list[str], flag: str) -> str:
    return call[call.index(flag) + 1]


def _text_of(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# The lookup
# --------------------------------------------------------------------------


@needs_jq
@pytest.mark.parametrize("login", _BOT_LOGINS)
def test_the_open_issue_the_bot_filed_gets_the_comment(tmp_path: Path, login: str):
    """GraphQL reports an app actor as `app/github-actions`; the REST spellings differ."""
    result, calls = _report(tmp_path, [_issue(42, _TITLE, login)])

    assert result.returncode == 0, result.stderr
    assert [call[:2] for call in calls] == [["issue", "list"], ["issue", "comment"]]
    assert calls[1][2] == "42"


@needs_jq
def test_an_issue_with_the_same_title_by_a_user_is_ignored_and_a_new_one_is_opened(tmp_path: Path):
    """Anyone can open an issue with this title; failures must not be reported into it."""
    result, calls = _report(tmp_path, [_issue(7, _TITLE, "some-user")])

    assert result.returncode == 0, result.stderr
    assert [call[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]
    assert _flag(calls[1], "--title") == _TITLE


@needs_jq
def test_a_title_that_only_shares_words_is_ignored_even_from_the_bot(tmp_path: Path):
    """`in:title` is a word match; this is the neighbour it would have matched."""
    near = [
        _issue(3, "CI failing on main branch", "app/github-actions"),
        _issue(4, "ci failing on main", "app/github-actions"),
        _issue(5, "main is failing CI", "app/github-actions"),
    ]
    result, calls = _report(tmp_path, near)

    assert result.returncode == 0, result.stderr
    assert [call[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]


@needs_jq
def test_the_exact_issue_is_found_among_lookalikes(tmp_path: Path):
    """The bot's exact-title issue wins over the user's copy listed before it."""
    issues = [
        _issue(1, _TITLE, "some-user"),
        _issue(2, "CI failing on main branch", "app/github-actions"),
        _issue(3, _TITLE, "app/github-actions"),
    ]
    _, calls = _report(tmp_path, issues)

    assert [call[:3] for call in calls] == [["issue", "list", "--state"], ["issue", "comment", "3"]]


@needs_jq
def test_no_open_issues_opens_one(tmp_path: Path):
    result, calls = _report(tmp_path, [])

    assert result.returncode == 0, result.stderr
    assert [call[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]


@needs_jq
def test_a_closed_issue_the_bot_filed_is_not_reported_into(tmp_path: Path):
    """A closed tracking issue means someone saw main go green; a new failure is news."""
    result, calls = _report(tmp_path, [_issue(42, _TITLE, "app/github-actions", state="CLOSED")])

    assert result.returncode == 0, result.stderr
    assert [call[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]


@needs_jq
def test_the_lookup_reads_the_author_it_filters_on(tmp_path: Path):
    """`gh` returns only the `--json` fields; drop `author` and every failure is a new issue."""
    _, calls = _report(tmp_path, [_issue(42, _TITLE, "app/github-actions")])

    assert set(_flag(calls[0], "--json").split(",")) >= {"number", "title", "author"}
    assert calls[1][:3] == ["issue", "comment", "42"]


@needs_jq
def test_with_two_bot_issues_open_the_first_listed_gets_the_comment(tmp_path: Path):
    """`gh issue list` lists newest first; one report lands in one issue, not both."""
    issues = [_issue(9, _TITLE, "app/github-actions"), _issue(4, _TITLE, "github-actions[bot]")]
    _, calls = _report(tmp_path, issues)

    assert [call[:3] for call in calls] == [["issue", "list", "--state"], ["issue", "comment", "9"]]


@needs_jq
def test_a_failed_lookup_fails_the_step_and_opens_nothing(tmp_path: Path):
    """An API error is not "no issue yet"; reading it as one files a duplicate on every outage."""
    (tmp_path / "issues.json.fail").write_text("", encoding="utf-8")
    result, calls = _report(tmp_path, [_issue(42, _TITLE, "app/github-actions")])

    assert result.returncode != 0
    assert "HTTP 502" in result.stderr, "the run log must say why the lookup failed"
    assert [call[:2] for call in calls] == [["issue", "list"]]


def test_the_lookup_lists_open_issues_and_never_searches(tmp_path: Path):
    """The search index lags, and a missed issue is a duplicate."""
    if shutil.which("jq") is None:
        pytest.skip("the stub applies the step's --jq filter with jq")
    _, calls = _report(tmp_path, [])

    lookup = calls[0]
    assert _flag(lookup, "--state") == "open"
    assert int(_flag(lookup, "--limit")) >= 1000, "a small --limit silently drops the tracking issue"
    assert "--search" not in lookup
    assert "--search" not in (_WORKFLOW.step(_STEP).run or "")


# The report
# --------------------------------------------------------------------------


@needs_jq
def test_the_issue_body_carries_the_date_the_commit_the_run_and_the_first_line(tmp_path: Path):
    _, calls = _report(tmp_path, [])

    body = _flag(calls[1], "--body")
    assert "failed on a push to `main` on 2026-01-02." in body
    assert f"Commit: {_ENV['HEAD_SHA']}" in body
    assert f"Run: {_ENV['RUN_URL']}" in body
    assert "\n    fix: a thing\n" in body
    assert "longer explanation" not in body, "only the first line of the message belongs in the report"


@needs_jq
def test_the_issue_body_is_exactly_the_report(tmp_path: Path):
    """The last paragraph is the only place that says release is blocked and who closes it."""
    _, calls = _report(tmp_path, [])

    assert _flag(calls[1], "--body") == (
        "The `CI` workflow failed on a push to `main` on 2026-01-02.\n\n"
        f"Commit: {_ENV['HEAD_SHA']}\n"
        f"Run: {_ENV['RUN_URL']}\n\n"
        "First line of the commit message:\n\n"
        "    fix: a thing\n\n"
        "`release.yml` will not release this commit while `test` is not green. "
        "This issue is not closed automatically; close it once `main` is green again."
    )


@needs_jq
def test_the_issue_is_dated_in_utc_to_the_day(tmp_path: Path):
    """The runner's clock is UTC only by default; the date must not depend on it."""
    _report(tmp_path, [])

    assert [record[1:] for record in _argv(tmp_path / "date-argv")] == [["-u", "+%Y-%m-%d"]]


@needs_jq
def test_the_comment_is_the_same_text_as_a_fresh_issue(tmp_path: Path):
    """A follow-up that dropped the run link would be unactionable."""
    _, opened = _report(tmp_path, [])
    other = tmp_path / "second"
    other.mkdir()
    _, commented = _report(other, [_issue(42, _TITLE, "app/github-actions")])

    assert _flag(commented[1], "--body") == _flag(opened[1], "--body")



@needs_jq
def test_a_commit_message_full_of_shell_syntax_stays_text(tmp_path: Path):
    """The message is attacker-influenced. It is data in `$COMMIT_MESSAGE`, never code."""
    marker = tmp_path / "pwned"
    hostile = f'$(touch {marker}) `touch {marker}`; touch {marker} # "\'\nsecond line'
    result, calls = _report(tmp_path, [], COMMIT_MESSAGE=hostile)

    assert result.returncode == 0, result.stderr
    assert not marker.exists()
    first_line = hostile.split("\n")[0]
    assert f"\n    {first_line}\n" in _flag(calls[1], "--body")


@needs_jq
def test_a_one_line_commit_message_is_reported_whole(tmp_path: Path):
    _, calls = _report(tmp_path, [], COMMIT_MESSAGE="ci: bump a pin")

    assert "\n    ci: bump a pin\n" in _flag(calls[1], "--body")


def test_no_event_expression_is_pasted_into_a_shell_script():
    """`${{ }}` in `run:` is substituted before the shell parses it."""
    assert not _workflow_steps.EXPR.search(_WORKFLOW.step(_STEP).run or "")
    env = _WORKFLOW.step(_STEP).env
    assert env["COMMIT_MESSAGE"] == "${{ github.event.workflow_run.head_commit.message }}"
    assert env["HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert env["RUN_URL"] == "${{ github.event.workflow_run.html_url }}"
    assert env["GH_REPO"] == "${{ github.repository }}"
    assert env["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"


def test_the_title_the_step_looks_up_is_the_title_it_opens():
    """The tests above supply `TITLE` themselves; this pins the one the workflow sets.

    Changing it orphans the open tracking issue: the next failure opens a second one.
    """
    step = _WORKFLOW.step(_STEP)
    assert step.env["TITLE"] == _TITLE
    body = step.run or ""
    assert ".title == env.TITLE" in body
    assert body.count('"$TITLE"') == 1 and '--title "$TITLE"' in body


# --------------------------------------------------------------------------
# The trigger, and the workflow around the step
# --------------------------------------------------------------------------


def _watched() -> list[str]:
    trigger = re.search(r"^on:\n  workflow_run:\n    workflows: \[(.+)\]$", _WORKFLOW.text, re.M)
    assert trigger, "auto-issues.yml no longer triggers on workflow_run"
    return [name.strip() for name in trigger.group(1).split(",")]


def _name_of(path: Path) -> str:
    return re.search(r"^name: (.+)$", _text_of(path), re.M).group(1).strip()


def test_the_trigger_names_the_workflows_it_watches_as_they_declare_themselves():
    """Rename a watched workflow and this one never fires for it again, with nothing failing."""
    assert _watched() == [
        _name_of(_CI),
        _name_of(_WORKFLOWS / "release.yml"),
        _name_of(_WORKFLOWS / "agent-audit.yml"),
    ]


# Scheduled workflows that open their own issue when a scheduled run fails.
_SELF_REPORTING = {"nightly-compliance.yml"}


def test_every_scheduled_workflow_is_watched_or_reports_for_itself():
    """A scheduled run is the one nobody watches; its failure must reach an issue."""
    watched = set(_watched())
    for path in _workflow_steps.workflow_files():
        if not re.search(r"^  schedule:$", _text_of(path), re.M):
            continue
        if path.name in _SELF_REPORTING:
            assert "gh issue create" in _text_of(path), f"{path.name} no longer opens its own issue"
            continue
        assert _name_of(path) in watched, f"{path.name} runs on a schedule and nothing reports its failure"


def test_the_trigger_is_completed_runs_on_main_and_nothing_else():
    on = re.search(r"^on:\n((?:  .*\n)+)", _WORKFLOW.text, re.M)
    assert on
    assert on.group(1).splitlines() == [
        "  workflow_run:",
        "    workflows: [CI, Release MCPB, Agent audit trail]",
        "    types: [completed]",
        "    branches: [main]",
    ]


def test_ci_itself_still_runs_on_pushes_to_main():
    """`event == 'push'` below is only meaningful while CI is triggered by one."""
    assert re.search(r"^  push:\n    branches: \[main\]$", _text_of(_CI), re.M)


@pytest.mark.parametrize(
    "event, conclusion, reports",
    [
        ("push", "failure", True),
        ("push", "timed_out", True),
        ("push", "startup_failure", True),
        ("push", "success", False),
        # A run superseded by a newer one.
        ("push", "cancelled", False),
        ("schedule", "failure", True),
        ("schedule", "timed_out", True),
        ("schedule", "startup_failure", True),
        # What GitHub calls a run whose job was stopped by its `timeout-minutes`.
        ("schedule", "cancelled", True),
        ("schedule", "success", False),
        ("schedule", "skipped", False),
        ("pull_request", "failure", False),
        ("pull_request", "cancelled", False),
        ("workflow_dispatch", "failure", False),
        ("workflow_dispatch", "cancelled", False),
    ],
)
def test_only_a_red_push_or_scheduled_run_gets_a_job(event: str, conclusion: str, reports: bool):
    """`completed` also covers success, cancellation, and pull-request runs."""
    condition = re.search(r"^    if: (.+)$", _WORKFLOW.text, re.M)
    assert condition
    context = {"github.event.workflow_run.event": event, "github.event.workflow_run.conclusion": conclusion}
    # No `needs:` here, so the implicit `success()` has nothing to fail on.
    assert _workflow_steps.condition_is_true(condition.group(1), context, []) is reports


def test_each_step_reports_one_kind_of_run():
    """A push to main is only CI's; a run started by hand files nothing."""
    assert _WORKFLOW.step(_STEP).if_.split(" && ") == [
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.name == 'CI'",
    ]
    assert _WORKFLOW.step(_SCHEDULED_STEP).if_ == "github.event.workflow_run.event == 'schedule'"


def test_the_workflow_may_write_issues_and_nothing_else():
    """No `contents`: it never checks out, and `gh issue` needs only `issues: write`."""
    permissions = re.search(r"^permissions:\n((?:  .*\n)+)", _WORKFLOW.text, re.M)
    assert permissions
    assert permissions.group(1).splitlines() == ["  issues: write"]


def test_two_failures_queue_rather_than_racing_into_two_issues():
    assert re.search(r"^concurrency:\n  group: \S+\n  cancel-in-progress: false\n  queue: max$", _WORKFLOW.text, re.M)


def test_the_job_runs_on_a_hosted_runner_where_gh_is_preinstalled():
    """The step installs nothing; `gh` and `jq` come with GitHub's Ubuntu image."""
    assert re.findall(r"^    runs-on: (.+)$", _WORKFLOW.text, re.M) == ["ubuntu-latest"]


def test_the_workflow_runs_no_repository_code_and_no_third_party_action():
    assert not re.search(r"^\s*(?:- )?uses:", _WORKFLOW.text, re.M)
    assert _WORKFLOW.run_step_names() == {_STEP, _SCHEDULED_STEP}


# --------------------------------------------------------------------------
# A failed scheduled run
# --------------------------------------------------------------------------

_SCHEDULED_ENV = {
    "GH_TOKEN": "x",
    "GH_REPO": "Danathar/goodreads-mcp",
    "HEAD_SHA": "0123456789abcdef0123456789abcdef01234567",
    "RUN_URL": "https://github.com/Danathar/goodreads-mcp/actions/runs/777",
}


def _report_scheduled(tmp_path: Path, issues: list[dict], workflow: str, conclusion: str = "failure"):
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    log = tmp_path / "argv"
    fixture = tmp_path / "issues.json"
    fixture.write_text(json.dumps(issues), encoding="utf-8")
    _write_stub(stubs, "gh", _recorder(log) + _workflow_steps.GH_ISSUE_LIST)
    _write_stub(stubs, "date", 'echo "2026-10-01"\n')
    result = _run(
        _WORKFLOW.body(_SCHEDULED_STEP),
        tmp_path,
        path_dirs=[stubs],
        env={**_SCHEDULED_ENV, "WORKFLOW_NAME": workflow, "CONCLUSION": conclusion, "FIXTURE": str(fixture)},
    )
    return result, [record[1:] for record in _argv(log)]


@needs_jq
@pytest.mark.parametrize("workflow", ["Release MCPB", "Agent audit trail"])
def test_a_failed_scheduled_run_opens_an_issue_named_for_its_workflow(tmp_path: Path, workflow: str):
    result, calls = _report_scheduled(tmp_path, [], workflow)
    assert result.returncode == 0, result.stderr
    create = calls[-1]
    assert create[:2] == ["issue", "create"]
    assert _flag(create, "--title") == f"Scheduled run failing: {workflow}"
    body = _flag(create, "--body")
    assert f"The scheduled `{workflow}` run failed on 2026-10-01." in body
    assert "Run: https://github.com/Danathar/goodreads-mcp/actions/runs/777" in body


@needs_jq
@pytest.mark.parametrize("workflow", ["Release MCPB", "Agent audit trail"])
def test_a_cancelled_scheduled_run_is_reported_as_cancelled(tmp_path: Path, workflow: str):
    result, calls = _report_scheduled(tmp_path, [], workflow, conclusion="cancelled")
    assert result.returncode == 0, result.stderr
    create = calls[-1]
    assert create[:2] == ["issue", "create"]
    assert _flag(create, "--title") == f"Scheduled run failing: {workflow}"
    body = _flag(create, "--body")
    assert f"The scheduled `{workflow}` run was cancelled on 2026-10-01." in body
    assert "A job that runs past its time limit ends `cancelled`" in body
    assert "with `prepare` ticked" not in body


@needs_jq
def test_a_failed_release_says_how_to_bump_the_version(tmp_path: Path):
    _, calls = _report_scheduled(tmp_path, [], "Release MCPB")
    assert "with `prepare` ticked" in _flag(calls[-1], "--body")


@needs_jq
def test_a_failed_audit_names_the_paths_a_person_has_to_merge(tmp_path: Path):
    _, calls = _report_scheduled(tmp_path, [], "Agent audit trail")
    body = _flag(calls[-1], "--body")
    assert "touched `.github/rulesets/**` or `.github/CODEOWNERS` was merged by a bot" in body
    assert ".claude/" not in body


@needs_jq
def test_a_second_scheduled_failure_comments_on_the_bot_issue(tmp_path: Path):
    issues = [
        _issue(4, "Scheduled run failing: Release MCPB", "someone"),
        _issue(9, "Scheduled run failing: Release MCPB", "app/github-actions"),
        _issue(11, "Scheduled run failing: Agent audit trail", "app/github-actions"),
    ]
    _, calls = _report_scheduled(tmp_path, issues, "Release MCPB")
    assert calls[-1][:3] == ["issue", "comment", "9"]


def test_the_scheduled_step_reads_every_event_field_from_env():
    step = _WORKFLOW.step(_SCHEDULED_STEP)
    assert not _workflow_steps.EXPR.search(step.run or "")
    assert step.env["WORKFLOW_NAME"] == "${{ github.event.workflow_run.name }}"
    assert step.env["CONCLUSION"] == "${{ github.event.workflow_run.conclusion }}"
    assert step.env["HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert step.env["RUN_URL"] == "${{ github.event.workflow_run.html_url }}"
