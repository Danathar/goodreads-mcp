"""Pin `scripts/next_version.py`, the rule that picks the next release version.

The `prepare` run of `release.yml` calls the script, and the hive runs the same
script to open the version-bump pull request itself (#533). So these tests
drive it the way both do: as a command, in a real throwaway git repository with
real tags, with the date pinned by `--date`. The cases are the ones the shell
in `prepare` handled before the rule moved here: this month's line when it has
no stable release, the next patch otherwise, pre-release tags left out, a given
version used as given once it is CalVer, and a tagged version refused.

The last tests join the two routes: `prepare` holds no rule of its own, and
its step prints the same number as the script for the same date and tags.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

import _workflow_steps

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "next_version.py"
_RELEASE = _ROOT / ".github" / "workflows" / "release.yml"
_RELEASE_TEXT = _RELEASE.read_text(encoding="utf-8")
_PREPARE = _workflow_steps.Workflow(_RELEASE, job="prepare")
_RUNBOOK = _ROOT / "docs" / "ai-ops-runbook.md"


def _load():
    spec = importlib.util.spec_from_file_location("next_version", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nv = _load()


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _repo(tmp_path: Path, tags: list[str]) -> Path:
    """A repository holding this checkout's version files and the script, tagged."""
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    _git(work, "init", "--quiet", "--initial-branch=main")
    shutil.copy2(_ROOT / "pyproject.toml", work / "pyproject.toml")
    shutil.copy2(_ROOT / "manifest.json", work / "manifest.json")
    shutil.copy2(_SCRIPT, work / "scripts" / "next_version.py")
    _git(work, "add", ".")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "initial")
    for tag in tags:
        _git(work, "tag", tag)
    return work


def _script(work: Path, *args: str, date: str = "2026-10-15") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/next_version.py", f"--date={date}", *args],
        cwd=work,
        capture_output=True,
        text=True,
    )


# --------------------------------------------------------------------------
# The pattern
# --------------------------------------------------------------------------


def test_the_script_holds_the_pattern_the_workflow_defines():
    match = re.search(r"^  CALVER_PATTERN: '(.+)'$", _RELEASE_TEXT, re.M)
    assert match, "release.yml no longer defines CALVER_PATTERN in its top-level env:"
    assert nv.CALVER_PATTERN == match.group(1)


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("2026.10.0", True),
        ("2026.1.12", True),
        ("2026.10.0b1", True),
        ("2026.10.0rc2", True),
        ("2026.09.0", False),
        ("2026.13.0", False),
        ("2026.10.01", False),
        ("2026.10.0b0", False),
        ("v2026.10.0", False),
        ("2026.10.0.post1", False),
        ("2026.10.0\n", False),  # Python's `$` alone would let this through
        ("2026.10.0\nversion=x", False),
    ],
)
def test_the_pattern_is_applied_to_the_whole_value(value: str, valid: bool):
    assert nv.is_calver(value) is valid


# --------------------------------------------------------------------------
# Deriving the version from the date and the tags
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tags", "date", "expected"),
    [
        ([], "2026-10-15", "2026.10.0"),  # the first release
        (["v0.1.1"], "2026-10-15", "2026.10.0"),  # the retired line is not this month's
        (["2026.9.0", "2026.9.4"], "2026-10-01", "2026.10.0"),  # a new month starts its line
        (["2025.12.4"], "2026-01-01", "2026.1.0"),  # and so does a new year
        (["2026.10.0"], "2026-10-15", "2026.10.1"),  # the next patch
        (["2026.10.0", "2026.10.1", "2026.10.2b1"], "2026-10-15", "2026.10.2"),  # a pre-release is no release
        (["2026.10.0b1"], "2026-10-15", "2026.10.0"),
        (["2026.10.0rc2", "2026.10.3rc1", "2026.10.2"], "2026-10-15", "2026.10.3"),
        (["2026.10.9", "2026.10.10"], "2026-10-15", "2026.10.11"),  # numbers, not text
        (["2026.10.0", "2026.11.0"], "2026-01-15", "2026.1.0"),  # 2026.1.* is not 2026.10.*
    ],
)
def test_the_next_version_comes_from_the_date_and_the_tags(tmp_path: Path, tags: list[str], date: str, expected: str):
    result = _script(_repo(tmp_path, tags), date=date)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{expected}\n", "stdout must carry the version alone"
    assert f"Derived {expected} (latest this month: " in result.stderr


def test_the_latest_release_is_named(tmp_path: Path):
    result = _script(_repo(tmp_path, ["2026.10.0", "2026.10.1"]))
    assert "Derived 2026.10.2 (latest this month: 2026.10.1)." in result.stderr

    result = _script(_repo(tmp_path / "empty", []))
    assert "Derived 2026.10.0 (latest this month: none)." in result.stderr


def test_a_tag_with_no_patch_number_is_refused_rather_than_guessed(tmp_path: Path):
    result = _script(_repo(tmp_path, ["2026.10.x"]))

    assert result.returncode == 1
    assert "::error::cannot read a patch number from tag 2026.10.x" in result.stderr
    assert result.stdout == ""


def test_outside_a_git_repository_deriving_is_refused(tmp_path: Path):
    """With no tags to read, the script stops instead of starting the month at .0."""
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    shutil.copy2(_SCRIPT, work / "scripts" / "next_version.py")
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path)}

    result = subprocess.run(
        [sys.executable, "scripts/next_version.py", "--date=2026-10-15"],
        cwd=work,
        capture_output=True,
        text=True,
        env=env,
    )

    assert result.returncode == 1
    assert "::error::git tag --list failed: " in result.stderr
    assert "not a git repository" in result.stderr
    assert result.stdout == ""


def test_the_date_defaults_to_today_in_utc(tmp_path: Path):
    import datetime

    work = _repo(tmp_path, [])
    before = datetime.datetime.now(datetime.timezone.utc).date()
    result = subprocess.run([sys.executable, "scripts/next_version.py"], cwd=work, capture_output=True, text=True)
    after = datetime.datetime.now(datetime.timezone.utc).date()

    # A run that crosses midnight UTC may read either day.
    assert result.returncode == 0, result.stderr
    assert result.stdout in {f"{day.year}.{day.month}.0\n" for day in (before, after)}, result.stdout


# --------------------------------------------------------------------------
# A version given by hand
# --------------------------------------------------------------------------


@pytest.mark.parametrize("given", ["2026.11.0", "2026.11.0rc1", "2026.10.1b2"])
def test_a_given_version_is_used_as_given(tmp_path: Path, given: str):
    result = _script(_repo(tmp_path, ["2026.10.0"]), f"--version={given}")

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{given}\n"
    assert f"Using the version given: {given}" in result.stderr


@pytest.mark.parametrize("given", ["2026.09.0", "v2026.10.0", "2026.10.0\nversion=x", "main; rm -rf /", "-x"])
def test_a_malformed_given_version_is_refused(tmp_path: Path, given: str):
    result = _script(_repo(tmp_path, []), f"--version={given}")

    assert result.returncode == 1
    assert f"::error::'{given}' is not CalVer YYYY.M.PATCH (e.g. 2026.10.0)," in result.stderr
    assert "Month must not be zero-padded; no 'v' prefix." in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(("tags", "given"), [(["2026.10.1"], "2026.10.1"), (["2026.10.0b1"], "2026.10.0b1")])
def test_a_version_that_is_already_tagged_is_refused(tmp_path: Path, tags: list[str], given: str):
    result = _script(_repo(tmp_path, tags), f"--version={given}")

    assert result.returncode == 1
    assert f"::error::Tag {given} already exists." in result.stderr
    assert result.stdout == ""


# --------------------------------------------------------------------------
# --write
# --------------------------------------------------------------------------


def test_write_sets_the_version_in_both_files_and_nothing_else(tmp_path: Path):
    import tomllib

    work = _repo(tmp_path, ["2099.12.0"])
    before_manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    before_pyproject = (work / "pyproject.toml").read_text(encoding="utf-8").splitlines()

    result = _script(work, "--write", date="2099-12-31")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "2099.12.1\n"
    assert json.loads((work / "manifest.json").read_text(encoding="utf-8")) == {**before_manifest, "version": "2099.12.1"}
    after = (work / "pyproject.toml").read_text(encoding="utf-8").splitlines()
    changed = [b for a, b in zip(before_pyproject, after, strict=True) if a != b]
    assert changed == ['version = "2099.12.1"'], changed
    assert tomllib.loads("\n".join(after))["project"]["version"] == "2099.12.1"
    assert sorted(_git(work, "diff", "--name-only").split()) == ["manifest.json", "pyproject.toml"]


def test_write_keeps_the_manifest_layout(tmp_path: Path):
    """Written the way `jq` printed it: two-space indent, non-ASCII kept, one trailing newline."""
    work = _repo(tmp_path, [])
    (work / "manifest.json").write_text('{\n  "version": "1",\n  "d": "café",\n  "l": []\n}\n', encoding="utf-8")

    result = _script(work, "--write")

    assert result.returncode == 0, result.stderr
    assert (work / "manifest.json").read_text(encoding="utf-8") == (
        '{\n  "version": "2026.10.0",\n  "d": "café",\n  "l": []\n}\n'
    )


def test_write_refuses_a_pyproject_with_no_version_line(tmp_path: Path):
    work = _repo(tmp_path, [])
    (work / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")

    result = _script(work, "--write")

    assert result.returncode == 1
    assert "::error::no `version" in result.stderr
    assert result.stdout == ""


def test_write_refuses_a_pyproject_with_no_project_table(tmp_path: Path):
    """A `version` line in some other table is not taken for the project's."""
    work = _repo(tmp_path, [])
    text = '[tool.other]\nversion = "1.0"\n'
    (work / "pyproject.toml").write_text(text, encoding="utf-8")

    result = _script(work, "--write")

    assert result.returncode == 1
    assert "::error::pyproject.toml has no [project] table" in result.stderr
    assert result.stdout == ""
    assert (work / "pyproject.toml").read_text(encoding="utf-8") == text


def test_without_write_nothing_changes(tmp_path: Path):
    work = _repo(tmp_path, [])

    result = _script(work)

    assert result.returncode == 0, result.stderr
    assert _git(work, "status", "--porcelain") == ""


# --------------------------------------------------------------------------
# prepare and the script are one rule
# --------------------------------------------------------------------------


def test_prepare_holds_no_version_rule_of_its_own():
    decide = _PREPARE.step("Decide the next version").run
    bump = _PREPARE.step("Bump pyproject.toml and manifest.json").run
    assert 'python3 scripts/next_version.py --version="$GIVEN_VERSION"' in decide
    assert 'python3 scripts/next_version.py --version="$VERSION" --write' in bump
    for body in (decide, bump):
        for rule in ("git tag --list", "date -u", "$CALVER_PATTERN", "jq ", "tomllib"):
            assert rule not in body, f"prepare decides {rule!r} itself again"


@pytest.mark.parametrize(
    ("tags", "given"),
    [([], ""), (["2026.10.0", "2026.10.1", "2026.10.2rc1"], ""), (["2026.10.0"], "2026.10.5")],
)
def test_prepare_prints_the_same_version_as_the_script(tmp_path: Path, tags: list[str], given: str):
    """The step run the way the runner runs it, against the script run directly."""
    work = _repo(tmp_path, tags)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # Pin the date the step's script reads, as `--date` pins the direct run.
    _workflow_steps.write_stub(stubs, "python3", f'exec "{sys.executable}" "$@" --date=2026-10-15\n')
    output = tmp_path / "github_output"

    step = _workflow_steps.run(
        _PREPARE.body("Decide the next version"),
        work,
        path_dirs=[stubs],
        env={"GIVEN_VERSION": given},
        github_output=output,
    )
    direct = _script(work, f"--version={given}")

    assert step.returncode == 0, step.stderr
    assert direct.returncode == 0, direct.stderr
    assert _workflow_steps.outputs(output) == {"version": direct.stdout.strip()}


# --------------------------------------------------------------------------
# The runbook's route for the hive
# --------------------------------------------------------------------------


def _runbook_section() -> str:
    text = _RUNBOOK.read_text(encoding="utf-8")
    match = re.search(r"^### A version-bump pull request without `prepare`\s*$(.*?)(?=^##)", text, re.M | re.S)
    assert match, "docs/ai-ops-runbook.md has no section headed 'A version-bump pull request without `prepare`'"
    return match.group(1)


def test_the_runbook_opens_the_same_pull_request_prepare_would():
    """Same script, same branch, same title and files as the prepare run's push step."""
    section = _runbook_section()
    push = _PREPARE.step("Push the release branch and link its pull request").run
    assert 'branch="release/$VERSION"' in push and "release/" in section
    assert 'git commit -m "chore(release): $VERSION"' in push and "`chore(release): <version>`" in section
    (add,) = re.findall(r"^\s*git add (.+)$", push, re.M)
    commands = re.search(r"```bash\n(.*?)```", section, re.S)
    assert commands, "the section no longer shows the commands"
    for line in commands.group(1).splitlines():
        if "next_version.py" in line:
            options = re.findall(r"next_version\.py((?: --[a-z]+)*)", line)
            assert options and set(" ".join(options).split()) <= {"--write"}, line
        if line.startswith("git diff"):
            assert line.split("-- ", 1)[1].split() == add.split()
    assert "python3 scripts/next_version.py --write" in commands.group(1)
    assert "git fetch --tags" in commands.group(1), "the script reads local tags; they must be fetched"
    assert "`Tag <version> already exists`" in section
    assert "Tag {version} already exists." in _SCRIPT.read_text(encoding="utf-8")
