"""`release.yml` is the only thing that publishes the bundle; nothing ran it.

The coverage gate measures `goodreads_mcp` and nothing else, so every line of
shell in `.github/workflows/**` sits outside it — a release step could be
deleted without moving the number a point. Until this file, no test opened
`release.yml` at all: the two workflows any test reads are `ci.yml` and
`labeler.yml`, and that read is a regex for `--cov-fail-under`, which is
reading a constant out of a file, not executing the step around it.

So these tests **run the steps**. Each `run:` body is extracted from the
workflow by indentation (the test extra is `pytest` + `pytest-cov`; there is no
PyYAML here and CI installs none), the `${{ }}` expressions GitHub would have
substituted are substituted with an explicit table that raises on anything
unknown, and the body is handed to `bash --noprofile --norc -e` exactly as the
runner hands it over — no step here sets `shell:`, so the runner adds no
`pipefail`; each step that needs it sets it itself, and that line is under
test like any other — in a temp directory, against fixture
files and real throwaway git repositories, with recording stubs on `PATH` for
the tools that would reach the network.

Since #165 the workflow has jobs that each run on their own: `prepare` pushes
the CalVer version-bump branch and links its pull request; `build-pypi` builds
the wheel and sdist in a checkout nothing else has run in (#175);
`build-mcpb` packs the bundle the same way, and `verify-mcpb` runs the suite
and starts a downloaded copy of it (#237); and `release` tags and publishes
the version the merged `pyproject.toml` carries — monthly, or by hand — and
runs no code from PyPI or npm. Inputs reach every script through `env:`, so
no `run:` body holds a `${{ }}` at all, and the tests pass inputs the same way.

The contracts here that are load-bearing:

- **The version-sync gate.** `docs/review-rubric.md` tells a reviewer that
  "`pyproject.toml` and `manifest.json` versions in sync — release CI fails",
  and `docs/risk-tiers.md` makes the paired bump a Tier 2 rule. That promise is
  five lines of shell in one step. It is exercised here both ways, and the
  committed tree is put through it.
- **The release gates.** The job refuses, first, any run that is not on the
  default branch and any commit that origin's default branch does not carry
  (#174: `workflow_dispatch` runs on whatever branch is picked). A scheduled
  run is opt-in; a month with no change under `goodreads_mcp/` is skipped; a
  red or unfinished `test` check refuses, and so does the absence of a passing
  one (`test` is the check `.github/rulesets/main.json` requires, and a commit
  with no `test` run has nothing red on it), while every other check run is
  ignored (#209); a version that is not CalVer, is already tagged, is not
  newer than the last stable release, or whose `b1`/`rc1` suffix disagrees
  with the `prerelease` box is refused before anything is written. The one
  taken tag let through is a failed attempt's own, on this commit with no
  release carrying the bundle: the re-run resumes it (#210), and the next
  release measures its changes from the last tag that really shipped. Every
  `steps.<id>.outputs.<name>` reference in the file is joined back to the
  body that writes it, because a typo there does not fail anything — it
  quietly skips the release.
- **The bundle is portable.** The v0.1.1 bundle vendored mcp's dependency
  closure with `pip install --target` on one runner, and four of those packages
  are compiled: the `.mcpb` declared three platforms and started on one (#89).
  Nothing ships pre-resolved now -- `manifest.json` launches through `uv run`,
  which resolves `pyproject.toml` on the user's machine -- and two steps hold
  that line: one fails the release if a compiled module is inside the bundle
  while the manifest lists more than one platform, the other unpacks the bundle
  and starts it with the manifest's own command, so a file `.mcpbignore` drops
  is caught before it ships.

A `run:` step that is not in one of the `_*EXECUTED` sets below fails the
last tests in the file, so a new step cannot be added without either running it
or saying out loud that it is not run.

The reader and the runner themselves live in `tests/_workflow_steps.py`, which
this file and `tests/test_nightly_compliance_workflow.py` share.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import zipfile

import pytest

import _workflow_steps

_ROOT = Path(__file__).resolve().parent.parent
_RELEASE = _ROOT / ".github" / "workflows" / "release.yml"
_RELEASE_TEXT = _RELEASE.read_text(encoding="utf-8")
_PYPROJECT = _ROOT / "pyproject.toml"
_MANIFEST = _ROOT / "manifest.json"
_NEXT_VERSION_SCRIPT = _ROOT / "scripts" / "next_version.py"
_RUBRIC = _ROOT / "docs" / "review-rubric.md"

# The release job's steps. Names are the workflow's own.
_BRANCH_STEP = "Refuse any commit that is not on main"
_ENABLED_STEP = "Check the schedule is enabled"
_DECIDE_STEP = "Decide whether to release"
_CHECKS_STEP = "Require a green test check on this commit"
_VERSION_STEP = "Read the version from pyproject.toml"
_SYNC_STEP = "Check manifest.json matches pyproject.toml"
_VALIDATE_STEP = "Validate the version"
_TAG_STEP = "Tag the approved commit"
_PUBLISH_STEP = "Create GitHub Release and upload .mcpb"
_SUMMARY_STEP = "Summarise"
_CLEANUP_STEP = "Clean up the bundle (avoid committing)"
# The release job's one step that touches the bundle before publishing it.
_DOWNLOAD_STEP = "Download the bundle"

# build-mcpb's steps: pack, check, upload.
_PACK_STEP = "Pack MCPB"
_COMPILED_STEP = "Check the bundle carries no compiled code"
_MCPB_UPLOAD_STEP = "Upload the bundle"
_DIGEST_STEP = "Record the bundle's digest"
_BUNDLE_CHECK_STEP = "Check the bundle is the one build-mcpb packed"

# verify-mcpb's `run:` steps: everything that installs from PyPI.
_PIP_STEP = "Upgrade pip"
_TEST_STEP = "Install test deps and run tests"
_LAUNCH_STEP = "Start the packed bundle the way the manifest launches it"

_PYPI_BUILD_STEP = "Build the PyPI distributions"
_PYPI_UPLOAD_STEP = "Upload the PyPI distributions"
_PYPI_DIGEST_STEP = "Record the distributions' digest"
_PYPI_DOWNLOAD_STEP = "Download the PyPI distributions"
_PYPI_CHECK_STEP = "Check the distributions are the ones build-pypi built"

# The release job's `run:` steps.
_EXECUTED = {
    _BRANCH_STEP,
    _ENABLED_STEP,
    _DECIDE_STEP,
    _CHECKS_STEP,
    _VERSION_STEP,
    _SYNC_STEP,
    _VALIDATE_STEP,
    _BUNDLE_CHECK_STEP,
    _TAG_STEP,
    _SUMMARY_STEP,
    _CLEANUP_STEP,
}

# The build jobs' `run:` steps.
_BUILD_EXECUTED = {_PYPI_BUILD_STEP, _PYPI_DIGEST_STEP}
_PUBLISH_PYPI_EXECUTED = {_PYPI_CHECK_STEP}
_BUILD_MCPB_EXECUTED = {_PACK_STEP, _COMPILED_STEP, _DIGEST_STEP}
_VERIFY_MCPB_EXECUTED = {_PIP_STEP, _TEST_STEP, _LAUNCH_STEP}

# The packer, pinned: `npx -y <this> pack`. ci.yml validates with the same one.
_PACKER_MATCH = re.search(r"npx -y (@anthropic-ai/mcpb\S*) pack", _RELEASE_TEXT)
assert _PACKER_MATCH, "release.yml no longer packs with npx -y @anthropic-ai/mcpb"
_PACKER = _PACKER_MATCH.group(1)

# The prepare job's `run:` steps.
_NEXT_STEP = "Decide the next version"
_BUMP_STEP = "Bump pyproject.toml and manifest.json"
_PR_STEP = "Push the release branch and link its pull request"

_PREPARE_EXECUTED = {_NEXT_STEP, _BUMP_STEP, _PR_STEP}

# The condition every release step after the decision shares, verbatim.
_GO_IF = "steps.decide.outputs.go == 'true'"
_WRITE_IF = f"{_GO_IF} && !inputs.dry_run"

# The one CalVer regex, as #165 specifies it, and as the workflow defines it.
_CALVER_SPEC = r"^[0-9]{4}\.(1[0-2]|[1-9])\.(0|[1-9][0-9]*)((b|rc)[1-9][0-9]*)?$"
_CALVER_MATCH = re.search(r"^  CALVER_PATTERN: '(.+)'$", _RELEASE_TEXT, re.M)
assert _CALVER_MATCH, "release.yml no longer defines CALVER_PATTERN in its top-level env:"
_CALVER = _CALVER_MATCH.group(1)

# The jq program the release job's gates hand to `gh api .../releases`: the
# tags of the published releases that carry the bundle.
_RELEASED_TAGS_MATCH = re.search(r"^      RELEASED_TAGS: '(.+)'$", _RELEASE_TEXT, re.M)
assert _RELEASED_TAGS_MATCH, "release.yml's release job no longer defines RELEASED_TAGS in its env:"
_RELEASED_TAGS = _RELEASED_TAGS_MATCH.group(1)

_OUTPUT_REF = _workflow_steps.OUTPUT_REF

_WORKFLOW = _workflow_steps.Workflow(_RELEASE, job="release")
_STEPS = _WORKFLOW.steps
_step = _WORKFLOW.step
_PREPARE = _workflow_steps.Workflow(_RELEASE, job="prepare")
_PUBLISH_PYPI = _workflow_steps.Workflow(_RELEASE, job="publish-pypi")
_BUILD_PYPI = _workflow_steps.Workflow(_RELEASE, job="build-pypi")
_BUILD_MCPB = _workflow_steps.Workflow(_RELEASE, job="build-mcpb")
_VERIFY_MCPB = _workflow_steps.Workflow(_RELEASE, job="verify-mcpb")
_write_stub = _workflow_steps.write_stub
_recorder = _workflow_steps.recorder
_argv = _workflow_steps.argv
_outputs = _workflow_steps.outputs


def _body(name: str, values: dict[str, str] | None = None) -> str:
    return _WORKFLOW.body(name, values)


@pytest.fixture(scope="module")
def python_shim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A `python` on PATH, which the runner has via setup-python and we don't.

    It must `exec` this interpreter rather than symlink it: a symlink resolves
    away from the virtualenv the suite is running in. `python3` is the same
    interpreter, for the prepare job, which uses the runner's own.
    """
    directory = tmp_path_factory.mktemp("python-shim")
    _write_stub(directory, "python", f'exec "{sys.executable}" "$@"\n')
    _write_stub(directory, "python3", f'exec "{sys.executable}" "$@"\n')
    return directory


def _run(
    body: str,
    cwd: Path,
    *,
    path_dirs: list[Path] | None = None,
    env: dict[str, str] | None = None,
    github_output: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return _workflow_steps.run(
        body,
        cwd,
        path_dirs=path_dirs,
        env={"CALVER_PATTERN": _CALVER, **(env or {})},
        github_output=github_output,
    )


# --------------------------------------------------------------------------
# The CalVer pattern
# --------------------------------------------------------------------------


def test_the_workflow_defines_the_calver_pattern_the_issue_specifies():
    """One regex owns the format (#165); both jobs read it from the top-level env."""
    assert _CALVER == _CALVER_SPEC
    assert _RELEASE_TEXT.count(_CALVER_SPEC) == 1, "the pattern is written out more than once"


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        ("2026.10.0", True),
        ("2026.1.0", True),
        ("2026.12.13", True),
        ("2026.10.0b1", True),
        ("2026.10.0rc12", True),
        ("2026.09.0", False),  # zero-padded month
        ("2026.13.0", False),
        ("2026.0.0", False),
        ("2026.10.01", False),  # zero-padded patch
        ("v2026.10.0", False),
        ("2026.10", False),
        ("26.10.0", False),
        ("2026.10.0b0", False),
        ("2026.10.0a1", False),
        ("2026.10.0.post1", False),
        ("0.1.2", False),
        ("2026.10.0\nx", False),
        ("2026.10.0\n", False),
    ],
)
def test_the_calver_pattern_accepts_exactly_the_documented_shape(tmp_path: Path, version: str, valid: bool):
    """Applied the way every step applies it: bash `=~`, anchored to the whole value."""
    result = _run('[[ "$V" =~ $CALVER_PATTERN ]]\n', tmp_path, env={"V": version})
    assert (result.returncode == 0) is valid


def test_the_pattern_is_never_applied_line_by_line():
    """`grep -E` would pass "2026.10.0<newline>anything" on its first line."""
    bodies = "".join(step.run or "" for workflow in (_WORKFLOW, _PREPARE) for step in workflow.steps)
    # prepare applies it inside scripts/next_version.py, with re.fullmatch;
    # tests/test_next_version.py pins that copy and its newline handling.
    assert bodies.count("=~ $CALVER_PATTERN ]]") == 3
    assert not re.search(r"grep[^\n]*CALVER_PATTERN", bodies)


def test_the_committed_version_is_a_valid_python_version():
    """PyPI takes the version unchanged; CalVer written this way is PEP 440."""
    match = re.search(r'^version = "(.+?)"', _PYPROJECT.read_text(encoding="utf-8"), re.M)
    assert match, "pyproject.toml no longer declares a version"
    version = match.group(1)
    assert re.fullmatch(r"[0-9]+(\.[0-9]+)*((b|rc)[0-9]+)?", version), version


# --------------------------------------------------------------------------
# Upgrade pip
# --------------------------------------------------------------------------


def test_the_pip_upgrade_step_runs_pip_from_the_selected_interpreter(tmp_path: Path):
    """`python -m pip`, not bare `pip` — the two can be different installs."""
    log = tmp_path / "argv"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "python", _recorder(log))

    result = _run(_VERIFY_MCPB.body(_PIP_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode == 0, result.stderr
    assert _argv(log) == [[str(stubs / "python"), "-m", "pip", "install", "--upgrade", "pip"]]


# --------------------------------------------------------------------------
# Read the version from pyproject.toml
# --------------------------------------------------------------------------


def _pyproject(version: str) -> str:
    return f'[project]\nname = "goodreads-mcp"\nversion = "{version}"\n'


def _read_version(
    tmp_path: Path, python_shim: Path, version: str, given: str = ""
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    (tmp_path / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    output = tmp_path / "github_output"
    result = _run(
        _body(_VERSION_STEP),
        tmp_path,
        path_dirs=[python_shim],
        env={"GIVEN_VERSION": given},
        github_output=output,
    )
    return result, _outputs(output)


def test_the_version_step_reads_the_version_off_pyproject(tmp_path: Path, python_shim: Path):
    result, outputs = _read_version(tmp_path, python_shim, "2026.10.0")

    assert result.returncode == 0, result.stderr
    assert outputs == {"version": "2026.10.0"}
    assert "Version: 2026.10.0" in result.stdout


def test_the_version_step_publishes_no_v_prefixed_tag(tmp_path: Path, python_shim: Path):
    """CalVer tags are the bare version; v0.1.1 is the last tag with a `v`."""
    _, outputs = _read_version(tmp_path, python_shim, "2026.10.0")
    assert "tag" not in outputs
    assert "v${{" not in _RELEASE_TEXT and "tag=v" not in _RELEASE_TEXT


def test_an_input_may_confirm_the_version(tmp_path: Path, python_shim: Path):
    result, outputs = _read_version(tmp_path, python_shim, "2026.10.0b1", given="2026.10.0b1")

    assert result.returncode == 0, result.stderr
    assert outputs == {"version": "2026.10.0b1"}


def test_an_input_may_not_choose_the_version(tmp_path: Path, python_shim: Path):
    """The number comes from the merged file; a different input is refused, not obeyed."""
    result, outputs = _read_version(tmp_path, python_shim, "2026.10.0", given="2026.10.1")

    assert result.returncode == 1
    assert "asked for 2026.10.1, but pyproject.toml says 2026.10.0" in result.stderr
    assert outputs == {}


@pytest.mark.parametrize("given", ["2026.09.0", "v2026.10.0", "2026.10.0\nversion=evil", "$(touch pwned)"])
def test_a_malformed_input_is_refused_before_it_is_used(tmp_path: Path, python_shim: Path, given: str):
    result, outputs = _read_version(tmp_path, python_shim, "2026.10.0", given=given)

    assert result.returncode == 1
    assert "is not CalVer" in result.stderr
    assert outputs == {}
    assert not (tmp_path / "pwned").exists()


def test_a_pyproject_that_is_not_calver_is_refused(tmp_path: Path, python_shim: Path):
    """0.1.x is retired; the first CalVer release has to come through `prepare`."""
    result, outputs = _read_version(tmp_path, python_shim, "0.1.2")

    assert result.returncode == 1
    assert "'0.1.2' is not CalVer" in result.stderr
    assert "prepare" in result.stderr
    assert outputs == {}


# --------------------------------------------------------------------------
# Check manifest.json matches pyproject.toml — the sync gate the rubric promises
# --------------------------------------------------------------------------

def _pair(directory: Path, pyproject_version: str, manifest_version: str) -> None:
    (directory / "pyproject.toml").write_text(_pyproject(pyproject_version), encoding="utf-8")
    (directory / "manifest.json").write_text(
        json.dumps({"name": "goodreads-mcp", "version": manifest_version}) + "\n", encoding="utf-8"
    )


def test_the_sync_gate_passes_when_the_two_versions_agree(tmp_path: Path, python_shim: Path):
    _pair(tmp_path, "2.0.0", "2.0.0")

    result = _run(_body(_SYNC_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 0, result.stderr
    assert "::error::" not in result.stdout


def test_the_sync_gate_fails_and_names_both_versions_on_a_mismatch(tmp_path: Path, python_shim: Path):
    """This is the whole of what `docs/review-rubric.md` calls "release CI fails"."""
    _pair(tmp_path, "2.0.0", "1.9.0")

    result = _run(_body(_SYNC_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 1
    assert "::error::manifest.json version (1.9.0) != pyproject.toml version (2.0.0)" in result.stdout


def test_the_sync_gate_fails_on_a_bumped_pyproject_with_a_stale_manifest(
    tmp_path: Path, python_shim: Path
):
    """The realistic direction of the mistake: bump one file, forget the other."""
    _pair(tmp_path, "0.1.2", "0.1.1")

    result = _run(_body(_SYNC_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 1


def test_the_committed_tree_passes_its_own_sync_gate(tmp_path: Path, python_shim: Path):
    """Run the real step against the real files, not a paraphrase of it."""
    shutil.copy2(_PYPROJECT, tmp_path / "pyproject.toml")
    shutil.copy2(_MANIFEST, tmp_path / "manifest.json")

    result = _run(_body(_SYNC_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 0, (
        "pyproject.toml and manifest.json have drifted apart; release CI would refuse this tree:\n"
        + result.stdout
    )


def test_the_rubric_still_promises_the_gate_this_file_exercises():
    """If the promise is reworded away, the tests above are guarding nothing stated."""
    prose = re.sub(r"\s+", " ", _RUBRIC.read_text(encoding="utf-8"))
    assert "`pyproject.toml` and `manifest.json` versions in sync — release CI fails" in prose
    assert "exit 1" in _step(_SYNC_STEP).run


# --------------------------------------------------------------------------
# The manifest names this fork, not the project it was forked from (#96)
#
# Claude Desktop shows a bundle's author and homepage from the manifest, and
# `mcpb validate` checks neither, so this is the only thing holding them. The
# manifest shipped with upstream's author and links next to this fork's
# `GPL-3.0-only`: people who installed the bundle were sent to another project
# for support, and the relicense was attributed to an author who released
# under MIT. Upstream's credit belongs in LICENSE.MIT and the README, where
# the MIT licence requires it to stay.

_FORK_OWNER = "Danathar"
_FORK_URL = f"https://github.com/{_FORK_OWNER}/goodreads-mcp"
_UPSTREAM_URL = "https://github.com/shreeyachand/goodreads-mcp"
_README = _ROOT / "README.md"
_LICENSE_MIT = _ROOT / "LICENSE.MIT"


def _manifest() -> dict:
    return json.loads(_MANIFEST.read_text(encoding="utf-8"))


def test_the_manifest_author_is_this_forks_maintainer():
    author = _manifest()["author"]
    assert author["name"] == _FORK_OWNER
    assert author["url"] == f"https://github.com/{_FORK_OWNER}"


def test_the_manifest_homepage_and_repository_point_at_this_fork():
    manifest = _manifest()
    assert manifest["homepage"] == _FORK_URL
    assert manifest["repository"] == {"type": "git", "url": _FORK_URL}


def test_the_manifest_license_is_the_forks_and_its_links_are_not_upstreams():
    """The pairing that was wrong: upstream's identity under this fork's licence."""
    manifest = _manifest()
    assert manifest["license"] == "GPL-3.0-only"
    text = json.dumps(manifest)
    assert "shreeyachand" not in text and "Shreeya" not in text


def test_upstream_credit_stays_where_the_readme_says_it_lives():
    """Moving the manifest off upstream must not move the attribution too."""
    readme = _README.read_text(encoding="utf-8")
    assert _UPSTREAM_URL in readme
    assert "LICENSE.MIT" in readme
    assert "Shreeya Chand" in _LICENSE_MIT.read_text(encoding="utf-8")



# --------------------------------------------------------------------------
# Real git repositories for the steps that read tags and history
# --------------------------------------------------------------------------


def _git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=directory,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(work: Path, path: str, text: str) -> None:
    target = work / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(work, "add", path)
    _git(work, "commit", "--quiet", "-m", f"change {path}")


def _repo_with_remote(tmp_path: Path) -> Path:
    """A real work repo with a real `origin`, so `git ls-remote` and pushes really run."""
    bare = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(bare)], check=True, capture_output=True
    )
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "--quiet", "--initial-branch=main")
    for path in ("goodreads_mcp/server.py", "docs/notes.md"):
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text("x\n", encoding="utf-8")
    shutil.copy2(_PYPROJECT, work / "pyproject.toml")
    shutil.copy2(_MANIFEST, work / "manifest.json")
    _git(work, "add", ".")
    _git(work, "commit", "--quiet", "-m", "initial")
    _git(work, "remote", "add", "origin", f"file://{bare}")
    _git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    return work


def _remote_tags(work: Path) -> list[str]:
    return sorted(
        line.split("refs/tags/")[1]
        for line in _git(work, "ls-remote", "--tags", "origin").splitlines()
        if not line.endswith("^{}")
    )


# --------------------------------------------------------------------------
# Refuse any commit that is not on main — the first thing the release job does
# --------------------------------------------------------------------------


def _branch_gate(work: Path, ref: str, sha: str, default: str = "main") -> subprocess.CompletedProcess[str]:
    return _run(_body(_BRANCH_STEP), work, env={"REF": ref, "DEFAULT": default, "GITHUB_SHA": sha})


def _head(work: Path) -> str:
    return _git(work, "rev-parse", "HEAD").strip()


def test_the_head_of_main_is_let_through(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    head = _head(work)

    result = _branch_gate(work, "refs/heads/main", head)

    assert result.returncode == 0, result.stderr
    assert f"{head[:12]} is on main" in result.stdout


def test_an_older_commit_that_main_has_moved_past_is_still_on_main(tmp_path: Path):
    """`is-ancestor`, not equality: the remote can move between checkout and this step."""
    work = _repo_with_remote(tmp_path)
    older = _head(work)
    _commit(work, "docs/notes.md", "later\n")
    _git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")

    assert _branch_gate(work, "refs/heads/main", older).returncode == 0


@pytest.mark.parametrize("ref", ["refs/heads/release/2026.10.0", "refs/heads/sec/some-fix", "refs/tags/2026.10.0"])
def test_a_run_dispatched_on_another_ref_is_refused_before_anything_is_fetched(tmp_path: Path, ref: str):
    """The version-bump branch is the one most likely to be picked by mistake: it
    carries the right version and has not been merged (#174)."""
    work = _repo_with_remote(tmp_path)

    result = _branch_gate(work, ref, _head(work))

    assert result.returncode == 1
    assert f"Releases run from main only; this run is on {ref}." in result.stderr
    assert not (work / ".git" / "FETCH_HEAD").exists(), "the ref was refused, so nothing should have been fetched"


def test_a_commit_the_remote_main_does_not_carry_is_refused(tmp_path: Path):
    """The ref says main, but the commit is not on origin's main: an unpushed or
    unmerged commit must not become a tag."""
    work = _repo_with_remote(tmp_path)
    _git(work, "checkout", "--quiet", "-b", "release/2026.10.0")
    _commit(work, "pyproject.toml", _pyproject("2026.10.0"))
    unmerged = _head(work)

    result = _branch_gate(work, "refs/heads/main", unmerged)

    assert result.returncode == 1
    assert f"Releases run from main only; {unmerged[:12]} is not on it." in result.stderr


def test_the_ancestry_check_asks_the_remote_not_the_checkout(tmp_path: Path):
    """A local `main` that has been moved onto the commit proves nothing; the
    step fetches origin's main and compares against that."""
    work = _repo_with_remote(tmp_path)
    _commit(work, "goodreads_mcp/server.py", "unpushed\n")
    unpushed = _head(work)
    assert _git(work, "branch", "--contains", unpushed).strip() == "* main"

    result = _branch_gate(work, "refs/heads/main", unpushed)

    assert result.returncode == 1
    assert f"{unpushed[:12]} is not on it" in result.stderr


def test_the_gate_follows_a_renamed_default_branch(tmp_path: Path):
    """The ruleset targets `~DEFAULT_BRANCH`; the gate reads the same setting, not the string "main"."""
    work = _repo_with_remote(tmp_path)
    _git(work, "push", "--quiet", "origin", "HEAD:refs/heads/trunk")

    assert _branch_gate(work, "refs/heads/trunk", _head(work), default="trunk").returncode == 0
    assert _branch_gate(work, "refs/heads/main", _head(work), default="trunk").returncode == 1


def test_an_unreachable_remote_refuses_instead_of_passing(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "remote", "set-url", "origin", f"file://{tmp_path / 'nowhere.git'}")

    assert _branch_gate(work, "refs/heads/main", _head(work)).returncode != 0


def test_the_gate_reads_the_ref_and_the_default_branch_from_the_event():
    step = _step(_BRANCH_STEP)
    assert step.env["REF"] == "${{ github.ref }}"
    assert step.env["DEFAULT"] == "${{ github.event.repository.default_branch }}"


def test_the_gate_is_the_first_step_after_the_checkout_and_is_unconditional():
    """Before the opt-in check, before the decision, before a dry run's exemptions:
    no input can turn it off, and nothing runs on an unreviewed commit first."""
    assert _STEPS[0].uses.startswith("actions/checkout@")
    assert _STEPS[1].name == _BRANCH_STEP
    assert _STEPS[1].if_ == ""


# --------------------------------------------------------------------------
# Check the schedule is enabled
# --------------------------------------------------------------------------


def _enabled(tmp_path: Path, event: str, opted_in: str) -> tuple[dict[str, str], str]:
    output = tmp_path / "github_output"
    summary = tmp_path / "summary"
    result = _run(
        _body(_ENABLED_STEP),
        tmp_path,
        env={"EVENT_NAME": event, "OPTED_IN": opted_in, "GITHUB_STEP_SUMMARY": str(summary)},
        github_output=output,
    )
    assert result.returncode == 0, result.stderr
    return _outputs(output), summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_a_scheduled_run_does_nothing_until_the_repository_opts_in(tmp_path: Path):
    outputs, summary = _enabled(tmp_path, "schedule", "false")
    assert outputs == {"go": "false"}
    assert "`AUTO_RELEASE_ENABLED` to `true`" in summary


def test_a_scheduled_run_proceeds_once_the_repository_opts_in(tmp_path: Path):
    assert _enabled(tmp_path, "schedule", "true")[0] == {"go": "true"}


@pytest.mark.parametrize("opted_in", ["true", "false"])
def test_a_manual_run_always_proceeds(tmp_path: Path, opted_in: str):
    assert _enabled(tmp_path, "workflow_dispatch", opted_in)[0] == {"go": "true"}


def test_the_opt_in_is_the_repository_variable():
    step = _step(_ENABLED_STEP)
    assert step.env["OPTED_IN"] == "${{ vars.AUTO_RELEASE_ENABLED == 'true' }}"
    assert step.env["EVENT_NAME"] == "${{ github.event_name }}"


# --------------------------------------------------------------------------
# Decide whether to release — only a change to the runtime package counts
# --------------------------------------------------------------------------


_BUNDLE = "goodreads-mcp.mcpb"


def _release(tag: str, *, draft: bool = False, assets: tuple[str, ...] = (_BUNDLE,)) -> dict:
    """One entry of `GET /repos/{owner}/{repo}/releases`, with the fields the gates read."""
    return {"tag_name": tag, "draft": draft, "assets": [{"name": name} for name in assets]}


def _releases_gh(directory: Path, pages: list[list[dict]]) -> Path:
    """A directory holding a `gh` that answers `gh api .../releases` with `pages`.

    It behaves like the real `gh api`: without `--paginate` only the first page
    is served, and the `--jq` program is applied to each page in turn, strings
    printed raw. Any other endpoint fails. Calls are appended to `gh-args`.
    """
    if shutil.which("jq") is None:
        pytest.skip("jq is not installed")
    stubs = directory / "gh-stub"
    stubs.mkdir(exist_ok=True)
    for index, releases in enumerate(pages or [[]]):
        (stubs / f"page-{index}.json").write_text(json.dumps(releases), encoding="utf-8")
    _write_stub(
        stubs,
        "gh",
        f'printf "%s\\n" "$*" >> "{stubs}/gh-args"\n'
        'case "$*" in "api "*"repos/o/r/releases "*) ;; *) exit 9 ;; esac\n'
        "paginate=false; filter=.\n"
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        "    --paginate) paginate=true ;;\n"
        '    --jq) filter="$2"; shift ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        f'for page in "{stubs}"/page-*.json; do\n'
        '  jq -r "$filter" "$page" || exit 1\n'
        '  [ "$paginate" = true ] || break\n'
        "done\n",
    )
    return stubs


def _published(*tags: str) -> list[list[dict]]:
    """One page listing a complete release for each tag."""
    return [[_release(tag) for tag in tags]]


def _run_decide(work: Path, force: str = "", pages: list[list[dict]] | None = None) -> subprocess.CompletedProcess[str]:
    """Run the step; unless `pages` says otherwise, every tag in `work` has a complete release."""
    if pages is None:
        pages = _published(*_git(work, "tag", "--list").split())
    return _run(
        _body(_DECIDE_STEP),
        work,
        path_dirs=[_releases_gh(work.parent, pages)],
        env={
            "FORCE": force,
            "GITHUB_STEP_SUMMARY": str(work / "summary"),
            "GH_TOKEN": "x",
            "GITHUB_REPOSITORY": "o/r",
            "RELEASED_TAGS": _RELEASED_TAGS,
        },
        github_output=work / "github_output",
    )


def _decide(
    work: Path, force: str = "", pages: list[list[dict]] | None = None
) -> tuple[dict[str, str], str]:
    result = _run_decide(work, force, pages)
    assert result.returncode == 0, result.stderr
    summary = work / "summary"
    return _outputs(work / "github_output"), summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_the_first_calver_release_goes_ahead_with_no_tags(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    assert _decide(work)[0] == {"go": "true"}


def test_the_v_prefixed_tags_of_the_retired_line_are_not_a_baseline(tmp_path: Path):
    """v0.1.1 is not a CalVer release, so the first CalVer release is still the first."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "v0.1.1")
    assert _decide(work)[0] == {"go": "true"}


def test_a_change_under_the_package_releases(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "goodreads_mcp/server.py", "changed\n")

    assert _decide(work)[0] == {"go": "true"}


def test_a_month_of_docs_tests_and_version_bumps_releases_nothing(tmp_path: Path):
    """A bump PR touches pyproject.toml and manifest.json; those must not count."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "docs/notes.md", "changed\n")
    _commit(work, "tests/test_new.py", "changed\n")
    _commit(work, "pyproject.toml", _PYPROJECT.read_text(encoding="utf-8") + "\n# bumped\n")
    _commit(work, "manifest.json", _MANIFEST.read_text(encoding="utf-8") + "\n")

    outputs, summary = _decide(work)

    assert outputs == {"go": "false"}
    assert "Nothing under `goodreads_mcp/` changed since **2026.9.0**" in summary
    assert "`force`" in summary


def test_force_releases_an_unchanged_package(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "docs/notes.md", "changed\n")

    assert _decide(work, force="true")[0] == {"go": "true"}


def test_the_baseline_is_the_newest_stable_tag_not_a_prerelease(tmp_path: Path):
    """A beta cut after the change must not hide that change from the stable release."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "goodreads_mcp/server.py", "changed\n")
    _git(work, "tag", "2026.10.0b1")

    assert _decide(work)[0] == {"go": "true"}


def test_the_baseline_is_sorted_as_versions_not_as_text(tmp_path: Path):
    """2026.10.0 is newer than 2026.9.0, though "1" sorts before "9"."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "goodreads_mcp/server.py", "changed\n")
    _git(work, "tag", "2026.10.0")

    assert _decide(work)[0] == {"go": "false"}


def test_a_tag_whose_release_failed_is_not_the_baseline(tmp_path: Path):
    """#210: the tag step pushed 2026.9.3, then the release step failed, so
    nothing shipped. The bump to 2026.9.4 that follows changes no package file,
    and measured from the orphan tag the fix it was meant to publish is skipped."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "-a", "2026.9.2", "-m", "Release 2026.9.2")
    _commit(work, "goodreads_mcp/server.py", "the fix\n")
    _git(work, "tag", "-a", "2026.9.3", "-m", "Release 2026.9.3")
    _commit(work, "pyproject.toml", _PYPROJECT.read_text(encoding="utf-8") + "\n# bumped\n")

    result = _run_decide(work, pages=_published("2026.9.2"))

    assert result.returncode == 0, result.stderr
    assert _outputs(work / "github_output") == {"go": "true"}
    assert "since 2026.9.2: 1." in result.stdout
    assert "Tag 2026.9.3 has no GitHub release with the bundle" in result.stdout


@pytest.mark.parametrize(
    "unfinished",
    [
        pytest.param(_release("2026.9.3", assets=()), id="published-without-the-bundle"),
        pytest.param(_release("2026.9.3", draft=True), id="left-a-draft"),
    ],
)
def test_a_release_the_bundle_never_reached_is_not_the_baseline(tmp_path: Path, unfinished: dict):
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.2")
    _commit(work, "goodreads_mcp/server.py", "the fix\n")
    _git(work, "tag", "2026.9.3")

    outputs, _ = _decide(work, pages=[[unfinished, _release("2026.9.2")]])

    assert outputs == {"go": "true"}


def test_the_baseline_is_found_on_a_later_page_of_releases(tmp_path: Path):
    """The releases endpoint pages at 30, newest first; the baseline can be on page two."""
    work = _repo_with_remote(tmp_path)
    _commit(work, "goodreads_mcp/server.py", "released\n")
    _git(work, "tag", "2026.9.0")
    _commit(work, "docs/notes.md", "changed\n")

    noise = [_release(f"v0.0.{n}") for n in range(30)]
    outputs, summary = _decide(work, pages=[noise, [_release("2026.9.0")]])

    assert outputs == {"go": "false"}
    assert "since **2026.9.0**" in summary


def test_an_unreadable_release_list_stops_the_decision(tmp_path: Path):
    """Read as "nothing released", a failed call would release as if this were the first."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "gh", "echo 'HTTP 502' >&2; exit 1\n")

    result = _run(
        _body(_DECIDE_STEP),
        work,
        path_dirs=[stubs],
        env={"FORCE": "", "GH_TOKEN": "x", "GITHUB_REPOSITORY": "o/r", "RELEASED_TAGS": _RELEASED_TAGS},
        github_output=work / "github_output",
    )

    assert result.returncode != 0
    assert _outputs(work / "github_output") == {}


# --------------------------------------------------------------------------
# Require a green test check on this commit
# --------------------------------------------------------------------------


def _check_runs(tmp_path: Path, *pages: list[dict]) -> subprocess.CompletedProcess[str]:
    """Run the step with a `gh` that answers the check-runs call with `pages`.

    The stub behaves like the real `gh api`: without `--paginate` only the first
    page is served, and the `--jq` expression is applied to each page in turn.
    Every call's path and flags are appended to `gh-args`, one line per call.
    """
    if shutil.which("jq") is None:
        pytest.skip("jq is not installed")
    for index, runs in enumerate(pages or ([],)):
        (tmp_path / f"page-{index}.json").write_text(json.dumps({"check_runs": runs}), encoding="utf-8")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(
        stubs,
        "gh",
        'printf "%s\\n" "$*" >> gh-args\n'
        "paginate=false; filter=.\n"
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        "    --paginate) paginate=true ;;\n"
        '    --jq) filter="$2"; shift ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        'for page in page-*.json; do\n'
        '  jq "$filter" "$page"\n'
        '  [ "$paginate" = true ] || break\n'
        "done\n",
    )
    return _run(
        _body(_CHECKS_STEP),
        tmp_path,
        path_dirs=[stubs],
        env={"GH_TOKEN": "x", "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "a" * 40, "REQUIRED_CHECK": "test"},
    )


def test_a_passed_test_check_lets_the_release_through(tmp_path: Path):
    result = _check_runs(
        tmp_path,
        [
            {"name": "test", "status": "completed", "conclusion": "success"},
            {"name": "label", "status": "completed", "conclusion": "skipped"},
            {"name": "release", "status": "in_progress", "conclusion": None},
        ],
    )

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "gh-args").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1, "the check runs are read once, so both questions see one snapshot"
    assert f"repos/o/r/commits/{'a' * 40}/check-runs" in calls[0]


@pytest.mark.parametrize(
    "other",
    [
        # prepare fails when main already carries an unreleased version, and
        # its run sits on the commit the release then runs on (3546dcf).
        {"name": "prepare", "status": "completed", "conclusion": "failure"},
        # ai-fix.yml, started by a comment anyone can post, attaches to
        # main's head (a4f25b4 carries three of these).
        {"name": "requested", "status": "completed", "conclusion": "failure"},
        # The nightly live run fails when Goodreads changes, not the code.
        {"name": "live", "status": "completed", "conclusion": "failure"},
        {"name": "live", "status": "in_progress", "conclusion": None},
        {"name": "label", "status": "completed", "conclusion": "cancelled"},
    ],
    ids=["prepare-failed", "requested-failed", "live-failed", "live-running", "label-cancelled"],
)
def test_a_red_check_other_than_test_does_not_stop_the_release(tmp_path: Path, other: dict):
    """Only `test` says whether the code is good. Any other red check run on
    main's head used to make it unreleasable until a new commit landed (#209)."""
    result = _check_runs(
        tmp_path,
        [other, {"name": "test", "status": "completed", "conclusion": "success"}],
    )

    assert result.returncode == 0, result.stderr
    assert other["name"] not in result.stderr


# The check-runs endpoint's default page size, which the step does not
# override; the paginated fixtures split their runs at exactly this boundary.
_CHECK_RUNS_PAGE = 30


def test_the_required_check_is_found_when_it_has_fallen_off_the_first_page(tmp_path: Path):
    """Main's head keeps collecting check runs after CI is done (nightly-compliance
    daily, ai-fix.yml per issue event), newest first. After a quiet week `test`
    is on the second page, and a gate that read one page would refuse a commit
    that passed CI."""
    noise = [{"name": "requested", "status": "completed", "conclusion": "skipped"}] * _CHECK_RUNS_PAGE
    result = _check_runs(
        tmp_path,
        noise,
        [{"name": "test", "status": "completed", "conclusion": "success"}],
    )

    assert result.returncode == 0, result.stderr
    assert "--paginate" in (tmp_path / "gh-args").read_text(encoding="utf-8")


def test_a_red_test_check_on_a_later_page_still_stops_the_release(tmp_path: Path):
    noise = [{"name": "requested", "status": "completed", "conclusion": "skipped"}] * _CHECK_RUNS_PAGE
    result = _check_runs(
        tmp_path,
        [{"name": "test", "status": "completed", "conclusion": "success"}] + noise[1:],
        [{"name": "test", "status": "completed", "conclusion": "failure"}],
    )

    assert result.returncode == 1
    assert f"the 'test' check on {'a' * 12} is not green" in result.stderr
    assert "test: failure" in result.stderr


@pytest.mark.parametrize(
    "status,conclusion,shown",
    [
        ("completed", "failure", "test: failure"),
        ("completed", "cancelled", "test: cancelled"),
        ("completed", "timed_out", "test: timed_out"),
        ("completed", "action_required", "test: action_required"),
        ("in_progress", None, "test: in_progress"),
        ("queued", None, "test: queued"),
    ],
)
def test_a_red_or_unfinished_test_check_stops_the_release(
    tmp_path: Path, status: str, conclusion: str | None, shown: str
):
    """Even beside a successful `test` run: a red one on the same commit
    means CI did not pass it cleanly."""
    result = _check_runs(
        tmp_path,
        [
            {"name": "test", "status": status, "conclusion": conclusion},
            {"name": "test", "status": "completed", "conclusion": "success"},
            {"name": "prepare", "status": "completed", "conclusion": "failure"},
        ],
    )

    assert result.returncode == 1
    assert shown in result.stderr.splitlines()
    assert "prepare" not in result.stderr, "other checks are neither judged nor listed"


def test_a_commit_with_no_checks_at_all_is_refused(tmp_path: Path):
    """The branches `prepare` pushes with github.token get no CI run, so their
    head has an empty check_runs list: nothing red, and nothing passed. That
    is the commit the gate used to wave through (#174)."""
    result = _check_runs(tmp_path, [])

    assert result.returncode == 1
    assert f"no successful 'test' check on {'a' * 12}" in result.stderr


def test_red_checks_without_the_required_one_are_refused(tmp_path: Path):
    """Other checks are ignored either way: whether they are green or red,
    a commit with no `test` run is one CI never ran on."""
    result = _check_runs(
        tmp_path,
        [
            {"name": "label", "status": "completed", "conclusion": "skipped"},
            {"name": "prepare", "status": "completed", "conclusion": "failure"},
            {"name": "release", "status": "in_progress", "conclusion": None},
        ],
    )

    assert result.returncode == 1
    assert "is not green" not in result.stderr
    assert "no successful 'test' check" in result.stderr


def test_the_required_check_is_the_one_the_ruleset_on_main_requires():
    """One name in two files: the check `release.yml` insists on is the check
    `.github/rulesets/main.json` makes a pull request wait for."""
    ruleset = json.loads((_ROOT / ".github" / "rulesets" / "main.json").read_text(encoding="utf-8"))
    (rule,) = [rule for rule in ruleset["rules"] if rule["type"] == "required_status_checks"]
    contexts = [check["context"] for check in rule["parameters"]["required_status_checks"]]
    assert contexts == [_step(_CHECKS_STEP).env["REQUIRED_CHECK"]]


# --------------------------------------------------------------------------
# Validate the version
# --------------------------------------------------------------------------


def _validate(
    work: Path, version: str, prerelease: str = "false", pages: list[list[dict]] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the step for `work`'s HEAD; unless `pages` says otherwise, every local tag has a complete release.

    Its outputs are in `_validate_outputs(work)`.
    """
    if pages is None:
        pages = _published(*_git(work, "tag", "--list").split())
    return _run(
        _body(_VALIDATE_STEP),
        work,
        path_dirs=[_releases_gh(work.parent, pages)],
        env={
            "VERSION": version,
            "PRERELEASE": prerelease,
            "GH_TOKEN": "x",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SHA": _head(work),
            "RELEASED_TAGS": _RELEASED_TAGS,
        },
        github_output=work.parent / "validate-output",
    )


def _validate_outputs(work: Path) -> dict[str, str]:
    return _outputs(work.parent / "validate-output")


@pytest.mark.parametrize(
    ("version", "prerelease", "ok"),
    [
        ("2026.10.0", "false", True),
        ("2026.10.0", "", True),  # a scheduled run has no inputs at all
        ("2026.10.0b1", "true", True),
        ("2026.10.0rc2", "true", True),
        ("2026.10.0b1", "false", False),
        ("2026.10.0rc1", "", False),
        ("2026.10.0", "true", False),
    ],
)
def test_the_suffix_and_the_prerelease_box_must_agree(tmp_path: Path, version: str, prerelease: str, ok: bool):
    work = _repo_with_remote(tmp_path)

    result = _validate(work, version, prerelease)

    assert (result.returncode == 0) is ok, result.stderr
    if not ok:
        assert "disagree" in result.stderr


def test_a_version_that_is_not_calver_is_refused(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    result = _validate(work, "0.1.2")
    assert result.returncode == 1
    assert "is not CalVer" in result.stderr


def test_an_existing_local_tag_is_refused(tmp_path: Path):
    """The tag being free is what proves the version was bumped."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.10.0")

    result = _validate(work, "2026.10.0")

    assert result.returncode == 1
    assert "Tag 2026.10.0 already exists" in result.stderr


def test_a_tag_only_on_the_remote_is_refused(tmp_path: Path):
    """Another run can tag and release after this checkout was made."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "-a", "2026.10.0", "-m", "release")
    _git(work, "push", "--quiet", "origin", "2026.10.0")
    _git(work, "tag", "-d", "2026.10.0")

    result = _validate(work, "2026.10.0", pages=_published("2026.10.0"))

    assert result.returncode == 1
    assert "Tag 2026.10.0 already exists" in result.stderr


def _failed_after_tagging(tmp_path: Path, version: str = "2026.10.0", annotated: bool = True) -> Path:
    """#210: an attempt pushed the tag on HEAD, then failed to create the release.

    The re-run's fresh checkout (fetch-depth 0) has the tag locally as well.
    """
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", *(["-a", "-m", f"Release {version}"] if annotated else []), version)
    _git(work, "push", "--quiet", "origin", version)
    return work


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
@pytest.mark.parametrize(
    "releases",
    [
        pytest.param([], id="no-release"),
        pytest.param([_release("2026.10.0", assets=())], id="release-without-the-bundle"),
        pytest.param([_release("2026.10.0", draft=True)], id="draft-release"),
    ],
)
def test_a_rerun_after_the_release_failed_resumes(tmp_path: Path, releases: list[dict], annotated: bool):
    work = _failed_after_tagging(tmp_path, annotated=annotated)

    result = _validate(work, "2026.10.0", pages=[releases])

    assert result.returncode == 0, result.stderr
    assert _validate_outputs(work) == {"resume": "true"}
    assert "Resuming" in result.stdout


def test_a_new_version_does_not_resume(tmp_path: Path):
    work = _repo_with_remote(tmp_path)

    assert _validate(work, "2026.10.0").returncode == 0
    assert _validate_outputs(work) == {"resume": "false"}


def test_a_tag_on_another_commit_is_refused_even_without_a_release(tmp_path: Path):
    """Only the commit the failed attempt tagged may finish it."""
    work = _failed_after_tagging(tmp_path)
    tagged = _head(work)
    _commit(work, "goodreads_mcp/server.py", "later\n")

    result = _validate(work, "2026.10.0", pages=[[]])

    assert result.returncode == 1
    assert f"Tag 2026.10.0 already exists (on {tagged[:12]}), not on {_head(work)[:12]}" in result.stderr
    assert "'prepare'" in result.stderr
    assert _validate_outputs(work) == {}


def test_a_released_tag_on_this_commit_is_refused(tmp_path: Path):
    """Re-running a release that finished must not publish it twice."""
    work = _failed_after_tagging(tmp_path)

    result = _validate(work, "2026.10.0", pages=_published("2026.10.0"))

    assert result.returncode == 1
    assert "Tag 2026.10.0 already exists, and its GitHub release already carries" in result.stderr
    assert _validate_outputs(work) == {}


def test_a_resume_is_still_measured_against_the_newest_stable_tag(tmp_path: Path):
    """An old failed run re-run after a newer release must not publish an older version."""
    work = _failed_after_tagging(tmp_path, "2026.9.3")
    _git(work, "tag", "2026.9.4")

    result = _validate(work, "2026.9.3", pages=_published("2026.9.4"))

    assert result.returncode == 1
    assert "2026.9.3 is not newer than the latest release 2026.9.4" in result.stderr


def test_an_unreadable_release_list_does_not_read_as_a_failed_release(tmp_path: Path):
    work = _failed_after_tagging(tmp_path)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "gh", "echo 'HTTP 502' >&2; exit 1\n")
    output = tmp_path / "github_output"

    result = _run(
        _body(_VALIDATE_STEP),
        work,
        path_dirs=[stubs],
        env={
            "VERSION": "2026.10.0",
            "PRERELEASE": "false",
            "GH_TOKEN": "x",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SHA": _head(work),
            "RELEASED_TAGS": _RELEASED_TAGS,
        },
        github_output=output,
    )

    assert result.returncode != 0
    assert _outputs(output) == {}


def test_a_longer_tag_on_the_remote_is_not_this_one(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.1.10")
    _git(work, "push", "--quiet", "origin", "2026.1.10")
    _git(work, "tag", "-d", "2026.1.10")

    assert _validate(work, "2026.1.1").returncode == 0


def test_an_unreachable_remote_fails_instead_of_reading_as_no_tag(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "remote", "set-url", "origin", f"file://{tmp_path / 'gone.git'}")

    assert _validate(work, "2026.10.0").returncode != 0


@pytest.mark.parametrize(
    ("tags", "version", "prerelease", "ok"),
    [
        (["2026.10.0"], "2026.10.1", "false", True),
        (["2026.10.0"], "2026.11.0", "false", True),
        (["2026.10.0"], "2026.9.5", "false", False),
        (["2026.9.0", "2026.10.0"], "2026.9.9", "false", False),
        (["2026.9.9", "2026.9.10"], "2026.9.10", "false", False),  # exists
        (["2026.9.9", "2026.9.10"], "2026.9.11", "false", True),
        (["2026.10.0"], "2026.10.0b1", "true", False),  # a beta of a released version
        (["2026.10.0"], "2026.11.0b1", "true", True),
        (["2026.10.0", "2026.11.0b1"], "2026.11.0", "false", True),  # stable after its beta
        (["2026.10.0", "2026.12.0rc1"], "2026.11.0", "false", True),  # betas are no baseline
        (["v0.1.1", "v9.9.9"], "2026.10.0", "false", True),  # the retired line
    ],
)
def test_a_version_must_be_newer_than_the_latest_stable_release(
    tmp_path: Path, tags: list[str], version: str, prerelease: str, ok: bool
):
    work = _repo_with_remote(tmp_path)
    for tag in tags:
        _git(work, "tag", tag)

    result = _validate(work, version, prerelease)

    assert (result.returncode == 0) is ok, result.stderr


def test_the_refusal_names_both_versions(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.10.0")

    result = _validate(work, "2026.9.5")

    assert "2026.9.5 is not newer than the latest release 2026.10.0" in result.stderr


# --------------------------------------------------------------------------
# Tag the approved commit
# --------------------------------------------------------------------------


def test_the_tag_step_pushes_an_annotated_tag_with_no_v_prefix(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    head = _git(work, "rev-parse", "HEAD").strip()

    result = _run(_body(_TAG_STEP), work, env={"VERSION": "2026.10.0", "RESUME": "false", "GH_TOKEN": "x"})

    assert result.returncode == 0, result.stderr
    assert _remote_tags(work) == ["2026.10.0"]
    assert _git(work, "cat-file", "-t", "2026.10.0").strip() == "tag"
    assert _git(work, "rev-parse", "2026.10.0^{commit}").strip() == head


def test_the_tag_step_writes_no_branch(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    before = _git(work, "ls-remote", "--heads", "origin")

    _run(_body(_TAG_STEP), work, env={"VERSION": "2026.10.0", "RESUME": "false", "GH_TOKEN": "x"})

    assert _git(work, "ls-remote", "--heads", "origin") == before


def test_a_resumed_run_leaves_the_tag_the_failed_attempt_pushed(tmp_path: Path):
    """#210: the tag is already on this commit, locally and on origin; tagging
    again would fail the re-run on `git tag` before the release is retried."""
    work = _failed_after_tagging(tmp_path)
    before = _git(work, "ls-remote", "--tags", "origin")
    assert _validate(work, "2026.10.0", pages=[[]]).returncode == 0

    result = _run(
        _body(_TAG_STEP),
        work,
        env={
            "VERSION": "2026.10.0",
            "RESUME": _validate_outputs(work)["resume"],
            "GH_TOKEN": "x",
            "GITHUB_SHA": _head(work),
        },
    )

    assert result.returncode == 0, result.stderr
    assert "not tagging again" in result.stdout
    assert _git(work, "ls-remote", "--tags", "origin") == before


# --------------------------------------------------------------------------
# Summarise
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dry_run", "expected"),
    [("true", "Dry run: **2026.10.0** is valid"), ("false", "Released **2026.10.0**."), ("", "Released **2026.10.0**.")],
)
def test_the_summary_says_whether_anything_was_published(tmp_path: Path, dry_run: str, expected: str):
    summary = tmp_path / "summary"

    result = _run(
        _body(_SUMMARY_STEP),
        tmp_path,
        env={"VERSION": "2026.10.0", "DRY_RUN": dry_run, "GITHUB_STEP_SUMMARY": str(summary)},
    )

    assert result.returncode == 0, result.stderr
    assert expected in summary.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# prepare: Decide the next version
# --------------------------------------------------------------------------


def _with_next_version_script(work: Path) -> None:
    """The prepare steps run scripts/next_version.py from the checkout; give the temp repo this one."""
    (work / "scripts").mkdir(exist_ok=True)
    shutil.copy2(_NEXT_VERSION_SCRIPT, work / "scripts" / "next_version.py")


def _next_version(
    tmp_path: Path, tags: list[str], given: str = "", month: str = "10"
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    work = _repo_with_remote(tmp_path)
    _with_next_version_script(work)
    for tag in tags:
        _git(work, "tag", tag)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    # The script reads today's date in UTC. A `python3` that adds --date pins
    # it, so the test does not move with the calendar.
    _write_stub(stubs, "python3", f'exec "{sys.executable}" "$@" --date=2026-{int(month):02d}-15\n')
    output = work / "github_output"
    result = _run(
        _PREPARE.body(_NEXT_STEP),
        work,
        path_dirs=[stubs],
        env={"GIVEN_VERSION": given},
        github_output=output,
    )
    return result, _outputs(output)


@pytest.mark.parametrize(
    ("tags", "month", "expected"),
    [
        ([], "10", "2026.10.0"),
        (["v0.1.1"], "10", "2026.10.0"),
        (["2026.9.0", "2026.9.4"], "10", "2026.10.0"),
        (["2026.10.0"], "10", "2026.10.1"),
        (["2026.10.0", "2026.10.1", "2026.10.2b1"], "10", "2026.10.2"),
        (["2026.10.9", "2026.10.10"], "10", "2026.10.11"),
        (["2026.10.0", "2026.11.0"], "1", "2026.1.0"),  # 2026.1.* is not 2026.10.*
        (["2026.10.0b1"], "10", "2026.10.0"),
    ],
)
def test_the_next_version_is_derived_from_the_date_and_the_tags(
    tmp_path: Path, tags: list[str], month: str, expected: str
):
    result, outputs = _next_version(tmp_path, tags, month=month)

    assert result.returncode == 0, result.stderr
    assert outputs == {"version": expected}


def test_an_explicit_version_is_used_as_given(tmp_path: Path):
    result, outputs = _next_version(tmp_path, ["2026.10.0"], given="2026.11.0rc1")

    assert result.returncode == 0, result.stderr
    assert outputs == {"version": "2026.11.0rc1"}


@pytest.mark.parametrize("given", ["2026.09.0", "v2026.10.0", "2026.10.0\nversion=x", "main; rm -rf /"])
def test_a_malformed_explicit_version_is_refused(tmp_path: Path, given: str):
    result, outputs = _next_version(tmp_path, [], given=given)

    assert result.returncode == 1
    assert "is not CalVer" in result.stderr
    assert outputs == {}


def test_prepare_refuses_a_version_that_is_already_tagged(tmp_path: Path):
    result, outputs = _next_version(tmp_path, ["2026.10.1"], given="2026.10.1")

    assert result.returncode == 1
    assert "Tag 2026.10.1 already exists" in result.stderr
    assert outputs == {}


# --------------------------------------------------------------------------
# prepare: Bump pyproject.toml and manifest.json
# --------------------------------------------------------------------------


def _bump(work: Path, python_shim: Path, version: str) -> subprocess.CompletedProcess[str]:
    pytest.importorskip("tomllib")
    _with_next_version_script(work)
    return _run(_PREPARE.body(_BUMP_STEP), work, path_dirs=[python_shim], env={"VERSION": version})


def test_the_bump_changes_the_version_in_both_files_and_nothing_else(tmp_path: Path, python_shim: Path):
    import tomllib

    work = _repo_with_remote(tmp_path)
    # The step runs on a copy of the repository's own pyproject.toml and
    # manifest.json, so the target must be a version the repository never
    # carries. A real one (this read 2026.10.0) stops changing anything, and
    # the test fails, on the day the repository is bumped to it.
    target = "2099.12.0"

    result = _bump(work, python_shim, target)

    assert result.returncode == 0, result.stderr
    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == {**json.loads(_MANIFEST.read_text(encoding="utf-8")), "version": target}
    before = _PYPROJECT.read_text(encoding="utf-8").splitlines()
    after = (work / "pyproject.toml").read_text(encoding="utf-8").splitlines()
    changed = [b for a, b in zip(before, after, strict=True) if a != b]
    assert changed == [f'version = "{target}"'], changed
    assert tomllib.loads("\n".join(after))["project"]["version"] == target
    assert result.stdout.count("+++ b/") == 2, "the step no longer shows the diff it made"


def test_the_bump_refuses_a_pyproject_without_a_project_version(tmp_path: Path, python_shim: Path):
    """The first `version =` after [project] belongs to another table here; tomllib catches it."""
    work = _repo_with_remote(tmp_path)
    _commit(work, "pyproject.toml", '[project]\nname = "x"\n\n[tool.other]\nversion = "1"\n')

    result = _bump(work, python_shim, "2026.10.0")

    assert result.returncode != 0
    assert "reads back as None" in result.stderr


def test_the_bump_refuses_a_pyproject_with_no_version_line(tmp_path: Path, python_shim: Path):
    work = _repo_with_remote(tmp_path)
    _commit(work, "pyproject.toml", '[project]\nname = "x"\n')

    result = _bump(work, python_shim, "2026.10.0")

    assert result.returncode != 0
    assert "no `version" in result.stderr


# --------------------------------------------------------------------------
# prepare: Push the release branch and link its pull request
# --------------------------------------------------------------------------


def _push_branch(work: Path, version: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]], str]:
    """Run the step with a recording `gh`, so any attempt to open the pull request shows."""
    log = work.parent / "gh-argv"
    stubs = work.parent / "bin"
    stubs.mkdir(exist_ok=True)
    _write_stub(stubs, "gh", _recorder(log))
    summary = work.parent / "summary"
    result = _run(
        _PREPARE.body(_PR_STEP),
        work,
        path_dirs=[stubs],
        env={
            "VERSION": version,
            "GITHUB_REPOSITORY": "Danathar/goodreads-mcp",
            "GITHUB_REF_NAME": "main",
            "GITHUB_STEP_SUMMARY": str(summary),
        },
    )
    return result, _argv(log), summary.read_text(encoding="utf-8") if summary.exists() else ""


def _bump_files(work: Path, version: str) -> None:
    (work / "pyproject.toml").write_text(_pyproject(version), encoding="utf-8")
    (work / "manifest.json").write_text(f'{{"version": "{version}"}}\n', encoding="utf-8")


_COMPARE = "https://github.com/Danathar/goodreads-mcp/compare/main...release/2026.10.0?expand=1"


def test_prepare_pushes_only_the_release_branch_and_links_its_pull_request(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    refs_before = _git(work, "ls-remote", "origin").splitlines()
    _bump_files(work, "2026.10.0")

    result, calls, summary = _push_branch(work, "2026.10.0")

    assert result.returncode == 0, result.stderr
    added = set(_git(work, "ls-remote", "origin").splitlines()) - set(refs_before)
    assert [line.split()[1] for line in added] == ["refs/heads/release/2026.10.0"]
    assert set(refs_before) <= set(_git(work, "ls-remote", "origin").splitlines()), "an existing ref was rewritten"
    sha = next(iter(added)).split()[0]
    assert _git(work, "log", "-1", "--format=%s", sha).strip() == "chore(release): 2026.10.0"
    assert sorted(_git(work, "diff", "--name-only", f"{sha}~1", sha).split()) == ["manifest.json", "pyproject.toml"]
    assert calls == [], "the step called gh; GitHub refuses pull requests from github.token here"
    assert _COMPARE in summary
    assert "Open the version-bump pull request" in summary


def test_a_rerun_reuses_the_pushed_branch_instead_of_failing_or_forcing(tmp_path: Path):
    work = _repo_with_remote(tmp_path)
    _bump_files(work, "2026.10.0")
    first, _, _ = _push_branch(work, "2026.10.0")
    assert first.returncode == 0, first.stderr
    pushed = _git(work, "ls-remote", "origin", "refs/heads/release/2026.10.0")

    # A re-run starts from a fresh checkout of main and makes its own bump.
    _git(work, "checkout", "--quiet", "main")
    _bump_files(work, "2026.10.0")
    (work.parent / "summary").unlink()
    result, calls, summary = _push_branch(work, "2026.10.0")

    assert result.returncode == 0, result.stderr
    assert _git(work, "ls-remote", "origin", "refs/heads/release/2026.10.0") == pushed, "the branch was rewritten"
    assert "already exists" in result.stdout
    assert calls == []
    assert _COMPARE in summary and "Reused the existing" in summary


def test_no_branch_when_the_files_are_already_at_the_version(tmp_path: Path):
    work = _repo_with_remote(tmp_path)

    result, calls, summary = _push_branch(work, "2026.10.0")

    assert result.returncode == 1
    assert "already at 2026.10.0" in result.stderr
    assert calls == []
    assert summary == ""
    assert not _git(work, "ls-remote", "origin", "refs/heads/release/*")


# --------------------------------------------------------------------------
# The workflow's shape: triggers, jobs, gates, and what reaches a shell
# --------------------------------------------------------------------------


def test_the_workflow_runs_monthly_and_by_hand_but_not_on_a_push():
    on_block = _RELEASE_TEXT.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
    assert '- cron: "0 9 1 * *"' in on_block
    assert "workflow_dispatch:" in on_block
    assert "push:" not in on_block and "branches:" not in on_block
    inputs = re.findall(r"^      ([a-z_]+):$", on_block, re.M)
    assert inputs == ["prepare", "version", "prerelease", "force", "dry_run"]


def test_a_run_is_only_ever_one_of_the_two_jobs():
    assert "  prepare:\n    if: github.event_name == 'workflow_dispatch' && inputs.prepare\n" in _RELEASE_TEXT
    assert "  release:\n    if: github.event_name != 'workflow_dispatch' || !inputs.prepare\n" in _RELEASE_TEXT


def _jobs() -> list[str]:
    """Every job in release.yml, by id, in file order."""
    return list(_workflow_steps.jobs(_RELEASE_TEXT)[0])


# A job holding this can push tags and create or edit any release and its
# assets, earlier releases' bundles included.
_WRITE_TOKEN = "    permissions:\n      contents: write\n"

# What runs code a package index serves: an install, a resolver, a packer, or
# the test runner, which imports every plugin and conftest its install brought.
_THIRD_PARTY_RUN = re.compile(r"\b(pip3?|npx|npm|uvx?|pytest)\b")
_THIRD_PARTY_SETUP = ("actions/setup-node", "astral-sh/setup-uv")


def test_no_job_that_can_write_the_repository_runs_code_from_pypi_or_npm():
    """Code that runs in a job reaches every later step of it (#237).

    A step can append `BASH_ENV=<script>` to `$GITHUB_ENV`, and every later
    `run:` step sources it with the token in its env; a hook it writes to
    .git/hooks runs inside `git tag` and `git push`. `persist-credentials:
    false` keeps the token off disk, not out of reach. So the unpinned
    closures of `pip install`, `uv run` and `npx` live in jobs that hold
    `contents: read`, and the jobs that can push a tag or edit a release run
    none of them.
    """
    writers = [job for job in _jobs() if _WRITE_TOKEN in _job_text(job)]
    assert "release" in writers and "prepare" in writers, writers
    for job in writers:
        workflow = _workflow_steps.Workflow(_RELEASE, job=job)
        for step in workflow.steps:
            assert not step.uses.startswith(_THIRD_PARTY_SETUP), f"{job}: {step.uses} sets up a package runner"
            for line in (step.run or "").splitlines():
                if line.strip().startswith("#"):
                    continue
                assert not _THIRD_PARTY_RUN.search(line), f"{job}: {step.name!r} runs {line.strip()!r}"


def test_no_run_body_interpolates_an_expression():
    """`${{ }}` is pasted into the script before bash parses it; inputs go through env:."""
    for workflow in (_WORKFLOW, _PREPARE, _PUBLISH_PYPI, _BUILD_MCPB, _VERIFY_MCPB):
        for step in workflow.steps:
            if step.run:
                assert "${{" not in step.run, f"{workflow.job}: {step.name!r} interpolates into its script"


def test_every_step_output_referenced_is_written_by_the_step_that_owns_it():
    """A reference to an output no body writes evaluates empty and skips the release silently."""
    seen = 0
    for workflow in (_WORKFLOW, _PREPARE):
        by_id = {step.id: step for step in workflow.steps if step.id}
        texts = [
            value
            for step in workflow.steps
            for value in (step.if_, step.run or "", *step.env.values(), *step.with_.values())
        ]
        references = set(_OUTPUT_REF.findall("\n".join(texts)))
        seen += len(references)
        for step_id, output in sorted(references):
            assert step_id in by_id, f"{workflow.job} reads steps.{step_id}.outputs.{output}, but no step has that id"
            body = by_id[step_id].run or ""
            assert f"{output}=" in body and "GITHUB_OUTPUT" in body, (
                f"steps.{step_id}.outputs.{output} is referenced but step {by_id[step_id].name!r} "
                f"never writes {output}= to $GITHUB_OUTPUT"
            )
    assert seen, "release.yml no longer wires any step output; this join is checking nothing"


def test_every_release_step_after_the_decision_is_gated_on_it():
    order = [step.name or step.uses for step in _STEPS]
    after = _STEPS[order.index(_DECIDE_STEP) + 1 :]
    assert _step(_DECIDE_STEP).if_ == "steps.enabled.outputs.go == 'true'"
    for step in after:
        if step.name == _CLEANUP_STEP:
            assert step.if_ == "always()"
            continue
        assert step.if_ in (_GO_IF, _WRITE_IF), f"step {step.name!r} is gated on {step.if_!r}"


def test_only_the_steps_that_write_are_skipped_on_a_dry_run():
    """A dry run still downloads the bundle `build-mcpb` packed and `verify-mcpb` started."""
    writers = [step.name for step in _STEPS if step.if_ == _WRITE_IF]
    assert writers == [_TAG_STEP, _PUBLISH_STEP]


def test_everything_is_checked_before_anything_is_written():
    order = [step.name for step in _STEPS]
    checks = [
        _BRANCH_STEP,
        _CHECKS_STEP,
        _VERSION_STEP,
        _SYNC_STEP,
        _VALIDATE_STEP,
        _DOWNLOAD_STEP,
        _BUNDLE_CHECK_STEP,
    ]
    assert [order.index(name) for name in checks] == sorted(order.index(name) for name in checks)
    assert max(order.index(name) for name in checks) < order.index(_TAG_STEP) < order.index(_PUBLISH_STEP)


def test_the_publish_step_releases_the_bare_version_with_the_bundle():
    step = _step(_PUBLISH_STEP)
    assert step.uses.startswith("softprops/action-gh-release@")
    assert step.id == "publish"
    assert step.with_["tag_name"] == "${{ steps.version.outputs.version }}"
    assert step.with_["name"] == "${{ steps.version.outputs.version }}"
    assert step.with_["generate_release_notes"] == "true"
    assert step.with_["prerelease"] == "${{ inputs.prerelease == true }}"
    assert step.with_["files"] == "*.mcpb"


def test_the_cleanup_step_runs_even_when_the_release_failed():
    assert _step(_CLEANUP_STEP).if_ == "always()"


def test_prepare_never_writes_main():
    body = _PREPARE.step(_PR_STEP).run
    assert 'git push origin "HEAD:refs/heads/$branch"' in body
    assert 'branch="release/$VERSION"' in body
    pushes = [line for step in _PREPARE.steps for line in (step.run or "").splitlines() if "git push" in line]
    assert len(pushes) == 1, pushes
    assert not any("--force" in line or "+HEAD" in line for line in pushes), pushes


# --------------------------------------------------------------------------
# Install test deps / vendor / pack / clean up
# --------------------------------------------------------------------------


def test_the_test_step_installs_the_test_extra_before_running_pytest(tmp_path: Path):
    log = tmp_path / "argv"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "pip", _recorder(log))
    _write_stub(stubs, "pytest", _recorder(log))

    result = _run(_VERIFY_MCPB.body(_TEST_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode == 0, result.stderr
    calls = [record[1:] for record in _argv(log)]
    assert calls == [["install", "-e", ".[test]"], ["-q"]]


def test_a_failing_test_run_stops_the_release(tmp_path: Path):
    """`-e` is the only thing between a red suite and a published bundle."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "pip", "exit 0\n")
    _write_stub(stubs, "pytest", "exit 1\n")

    result = _run(_VERIFY_MCPB.body(_TEST_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode != 0


def test_the_release_resolves_no_dependencies_ahead_of_the_user(tmp_path: Path):
    """No step installs the runtime dependencies into the tree that gets packed.

    That is what made v0.1.1 single-platform: `pip install --target ./vendor`
    on the runner picked the runner's wheels (#89). `uv run` in the manifest
    resolves `pyproject.toml` on the user's machine instead, so the release
    has nothing to vendor. Every `pip install` the workflow still runs is
    checked to be the test-extra install, into the runner's own environment.
    """
    commands = [
        line.strip()
        for job in _jobs()
        for step in _workflow_steps.Workflow(_RELEASE, job=job).steps
        if step.run
        for line in step.run.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    installs = [line for line in commands if re.search(r"\bpip\b.*\binstall\b", line)]
    assert installs == ["python -m pip install --upgrade pip", 'pip install -e ".[test]"'], (
        f"release.yml installs something beyond the test extra: {installs}"
    )
    assert not [line for line in commands if "--target" in line], (
        "release.yml installs packages into the tree that gets packed"
    )


def test_the_pack_step_invokes_the_mcpb_packer_and_lists_the_bundle(tmp_path: Path):
    log = tmp_path / "argv"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "npx", _recorder(log) + "touch goodreads-mcp.mcpb\n")

    result = _run(_BUILD_MCPB.body(_PACK_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode == 0, result.stderr
    assert [record[1:] for record in _argv(log)] == [["-y", _PACKER, "pack"]]
    assert "goodreads-mcp.mcpb" in result.stdout


def test_the_packer_is_pinned_to_the_version_ci_validates_with():
    """`npx -y @anthropic-ai/mcpb` unpinned runs whatever npm serves that minute (#175)."""
    assert re.fullmatch(r"@anthropic-ai/mcpb@\d+\.\d+\.\d+", _PACKER), _PACKER
    ci = _workflow_steps.Workflow(_ROOT / ".github" / "workflows" / "ci.yml", job="test")
    assert f"npx -y {_PACKER} validate" in ci.step("Validate MCPB manifest").run


def test_a_failed_pack_stops_the_release(tmp_path: Path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "npx", "exit 1\n")

    result = _run(_BUILD_MCPB.body(_PACK_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode != 0


def test_the_pack_step_tolerates_a_packer_that_produced_nothing(tmp_path: Path):
    """Recorded, not endorsed: the listing falls through to `find`, so a packer
    that exits 0 without writing a bundle leaves the step green. The compiled-code
    check that follows it refuses to run with no bundle, which is where that
    release now stops."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "npx", "exit 0\n")

    result = _run(_BUILD_MCPB.body(_PACK_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode == 0
    assert ".mcpb" not in result.stdout


# --------------------------------------------------------------------------
# Check the bundle carries no compiled code — the guard #89 asked for
# --------------------------------------------------------------------------


def _manifest_with_platforms(directory: Path, platforms: list[str]) -> None:
    """The real manifest, with only its platform list changed."""
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    manifest["compatibility"]["platforms"] = platforms
    (directory / "manifest.json").write_text(json.dumps(manifest) + "\n", encoding="utf-8")


def _bundle(directory: Path, *names: str, manifest: Path = _MANIFEST) -> Path:
    """A `.mcpb` -- a zip -- holding the real manifest and the named empty files."""
    path = directory / "goodreads-mcp.mcpb"
    with zipfile.ZipFile(path, "w") as archive:
        archive.write(manifest, "manifest.json")
        for name in names:
            archive.writestr(name, "")
    return path


_PURE = ("pyproject.toml", "goodreads_mcp/__init__.py", "goodreads_mcp/server.py")
_COMPILED_V011 = (
    "vendor/_cffi_backend.cpython-311-x86_64-linux-gnu.so",
    "vendor/cryptography/hazmat/bindings/_rust.abi3.so",
    "vendor/pydantic_core/_pydantic_core.cpython-311-x86_64-linux-gnu.so",
    "vendor/rpds/rpds.cpython-311-x86_64-linux-gnu.so",
)


def test_the_compiled_check_passes_a_pure_python_bundle_for_every_platform(
    tmp_path: Path, python_shim: Path
):
    _manifest_with_platforms(tmp_path, ["darwin", "win32", "linux"])
    _bundle(tmp_path, *_PURE)

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 0, result.stderr
    assert "0 compiled" in result.stdout


def test_the_compiled_check_would_have_failed_the_v011_bundle(tmp_path: Path, python_shim: Path):
    """The four modules #89 found in the release, against the manifest's three platforms."""
    _manifest_with_platforms(tmp_path, ["darwin", "win32", "linux"])
    _bundle(tmp_path, *_PURE, *_COMPILED_V011)

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 1
    assert "::error::" in result.stdout
    for module in _COMPILED_V011:
        assert module in result.stdout, f"the failure does not name {module}"


@pytest.mark.parametrize("extension", [".so", ".pyd", ".dylib"])
def test_the_compiled_check_recognises_every_native_module_suffix(
    tmp_path: Path, python_shim: Path, extension: str
):
    """`.so` is a Linux or macOS extension module, `.pyd` a Windows one, and
    `.dylib` a shared library a macOS wheel ships alongside its module."""
    _manifest_with_platforms(tmp_path, ["darwin", "win32"])
    _bundle(tmp_path, *_PURE, f"vendor/native{extension}")

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 1


def test_the_compiled_check_allows_native_modules_in_a_single_platform_bundle(
    tmp_path: Path, python_shim: Path
):
    """A bundle that declares one platform may carry that platform's wheels.

    This is the narrowing #89 offered as the fallback, and the check leaves
    that door open rather than forbidding vendoring outright.
    """
    _manifest_with_platforms(tmp_path, ["linux"])
    _bundle(tmp_path, *_PURE, *_COMPILED_V011)

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])

    assert result.returncode == 0, result.stderr


def test_the_compiled_check_refuses_to_run_without_exactly_one_bundle(
    tmp_path: Path, python_shim: Path
):
    """No bundle is a packer that silently produced nothing; two is ambiguous."""
    _manifest_with_platforms(tmp_path, ["darwin", "win32", "linux"])

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])
    assert result.returncode == 1
    assert "::error::expected exactly one .mcpb" in result.stdout

    _bundle(tmp_path, *_PURE)
    shutil.copy2(tmp_path / "goodreads-mcp.mcpb", tmp_path / "goodreads-mcp-old.mcpb")

    result = _run(_BUILD_MCPB.body(_COMPILED_STEP), tmp_path, path_dirs=[python_shim])
    assert result.returncode == 1
    assert "::error::expected exactly one .mcpb" in result.stdout


def test_the_committed_manifest_declares_more_than_one_platform():
    """The compiled-code check only bites while this is true; say so if it stops being."""
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    assert len(manifest["compatibility"]["platforms"]) > 1, (
        "manifest.json now declares a single platform, so the compiled-code check in "
        "release.yml no longer guards against #89; narrow the check or the manifest on purpose"
    )


# --------------------------------------------------------------------------
# Start the packed bundle the way the manifest launches it
# --------------------------------------------------------------------------


def _launch(tmp_path: Path, python_shim: Path, uv_script: str) -> subprocess.CompletedProcess[str]:
    """Run the launch step against `tmp_path` with `uv_script` standing in for `uv`."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "uv", uv_script)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    return _run(
        _VERIFY_MCPB.body(_LAUNCH_STEP),
        tmp_path,
        path_dirs=[stubs, python_shim],
        env={"RUNNER_TEMP": str(runner_temp)},
    )


def test_the_launch_step_runs_the_manifests_command_against_the_unpacked_bundle(
    tmp_path: Path, python_shim: Path
):
    """The argv is the committed manifest's `command` + `args`, `${__dirname}` and all.

    The test builds the expectation from the manifest the same way, so this
    is not a second copy of the launch command: it says the step runs what the
    manifest says, whatever that is.
    """
    _bundle(tmp_path, *_PURE)
    log = tmp_path / "argv"

    result = _launch(tmp_path, python_shim, _recorder(log))

    assert result.returncode == 0, result.stderr
    root = tmp_path / "runner-temp" / "bundle"
    config = json.loads(_MANIFEST.read_text(encoding="utf-8"))["server"]["mcp_config"]
    expected = [arg.replace("${__dirname}", str(root)) for arg in (config["command"], *config["args"])]
    (call,) = _argv(log)
    assert call[1:] == expected[1:]
    assert Path(call[0]).name == expected[0]
    assert "${__dirname}" not in " ".join(call), "the bundle root was not substituted"


def test_the_launch_step_unpacks_every_file_of_the_bundle_first(tmp_path: Path, python_shim: Path):
    """`uv run` reads pyproject.toml and the package out of the unpacked tree."""
    _bundle(tmp_path, *_PURE)

    result = _launch(tmp_path, python_shim, "exit 0\n")

    assert result.returncode == 0, result.stderr
    root = tmp_path / "runner-temp" / "bundle"
    for name in ("manifest.json", *_PURE):
        assert (root / name).is_file(), f"{name} was not unpacked before the launch"


def test_the_launch_step_reads_the_manifest_that_is_inside_the_bundle(tmp_path: Path, python_shim: Path):
    """The bundle's manifest, not the checkout's, is what a user's host will read."""
    inner = tmp_path / "inner-manifest.json"
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"))
    manifest["server"]["mcp_config"]["args"] = ["run", "--directory", "${__dirname}", "python", "-c", "pass"]
    inner.write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    _bundle(tmp_path, *_PURE, manifest=inner)
    log = tmp_path / "argv"

    result = _launch(tmp_path, python_shim, _recorder(log))

    assert result.returncode == 0, result.stderr
    (call,) = _argv(log)
    assert call[-2:] == ["-c", "pass"]


def test_the_launch_step_gives_the_server_an_empty_stdin(tmp_path: Path, python_shim: Path):
    """EOF is what makes a healthy stdio server exit; an open pipe would hang the release."""
    _bundle(tmp_path, *_PURE)

    result = _launch(tmp_path, python_shim, "cat > read.txt\n")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "read.txt").read_text(encoding="utf-8") == ""


def test_a_bundle_that_does_not_start_stops_the_release(tmp_path: Path, python_shim: Path):
    _bundle(tmp_path, *_PURE)

    result = _launch(tmp_path, python_shim, "echo 'ModuleNotFoundError: goodreads_mcp' >&2\nexit 1\n")

    assert result.returncode == 1
    assert "ModuleNotFoundError" in result.stderr


def test_the_launch_step_starts_from_a_clean_unpack_directory(tmp_path: Path, python_shim: Path):
    """A `.venv` left by an earlier run must not hide a bundle that no longer resolves."""
    _bundle(tmp_path, *_PURE)
    stale = tmp_path / "runner-temp" / "bundle" / ".venv"
    stale.mkdir(parents=True)
    (stale / "stale").write_text("", encoding="utf-8")

    result = _launch(tmp_path, python_shim, "exit 0\n")

    assert result.returncode == 0, result.stderr
    assert not stale.exists()


def test_the_release_installs_uv_before_it_starts_the_bundle():
    """The launch step's `uv` comes from the setup action, not from the runner image."""
    order = [step.name or step.uses for step in _VERIFY_MCPB.steps]
    (setup,) = [step for step in _VERIFY_MCPB.steps if step.uses.startswith("astral-sh/setup-uv@")]
    assert order.index(setup.name) < order.index(_LAUNCH_STEP)


def test_the_bundle_is_packed_before_any_third_party_python_code_runs():
    """The `.mcpb` the release attaches is packed from a fresh checkout and uploaded at once (#237).

    Packed after `pip install -e` and `pytest` in one tree, any code their
    unpinned closures carry could rewrite goodreads_mcp/ before the pack, or
    the `.mcpb` after it, and the release would ship the result to every host
    that installs it. The only code that runs before the upload here is the
    setup actions and the pinned packer.
    """
    assert [step.uses.split("@")[0] for step in _BUILD_MCPB.steps] == [
        "actions/checkout",
        "actions/setup-python",
        "actions/setup-node",
        "",
        "",
        "",
        "actions/upload-artifact",
    ]
    assert _BUILD_MCPB.steps[0].with_["persist-credentials"] == "false"
    upload = _BUILD_MCPB.step(_MCPB_UPLOAD_STEP).with_
    assert (upload["name"], upload["path"], upload["if-no-files-found"]) == ("mcpb", "*.mcpb", "error")
    # verify-mcpb and release each start from that artifact, not a pack of their own.
    for workflow in (_VERIFY_MCPB, _WORKFLOW):
        assert workflow.step(_DOWNLOAD_STEP).uses.startswith("actions/download-artifact@")
        assert workflow.step(_DOWNLOAD_STEP).with_["name"] == "mcpb"
    assert _step(_PUBLISH_STEP).with_["files"] == "*.mcpb"
    for job in ("build-mcpb", "verify-mcpb"):
        text = _job_text(job)
        assert "    permissions:\n      contents: read\n" in text, job
        # Same gate as `release`: they run with it, never beside `prepare`.
        assert re.search(r"^    if: (.+)$", text, re.M).group(1) == re.search(
            r"^    if: (.+)$", _job_text("release"), re.M
        ).group(1), job
    assert _VERIFY_MCPB.steps[0].with_["persist-credentials"] == "false"


def _two_bundles(tmp_path: Path) -> tuple[bytes, bytes]:
    """The bundle `build-mcpb` packed, and one of the same name that differs by a byte."""
    packed = b"PK packed by build-mcpb"
    return packed, packed[:-1] + b"!"


def test_the_digest_step_records_the_sha256_of_the_one_bundle(tmp_path: Path):
    packed, _ = _two_bundles(tmp_path)
    (tmp_path / "goodreads-mcp.mcpb").write_bytes(packed)
    output = tmp_path / "github-output"

    result = _run(_BUILD_MCPB.body(_DIGEST_STEP), tmp_path, github_output=output)

    assert result.returncode == 0, result.stderr
    assert _outputs(output) == {"sha256": hashlib.sha256(packed).hexdigest()}


@pytest.mark.parametrize("names", [(), ("a.mcpb", "b.mcpb")], ids=["none", "two"])
def test_the_digest_step_refuses_anything_but_exactly_one_bundle(tmp_path: Path, names: tuple[str, ...]):
    for name in names:
        (tmp_path / name).write_bytes(b"PK")
    output = tmp_path / "github-output"

    result = _run(_BUILD_MCPB.body(_DIGEST_STEP), tmp_path, github_output=output)

    assert result.returncode == 1
    assert "::error::expected exactly one .mcpb" in result.stderr
    assert _outputs(output) == {}


def test_the_bundle_digest_is_a_job_output_the_release_job_reads():
    """The digest crosses jobs as an output, fixed when `build-mcpb` ends.

    An artifact is looked up by name and can be deleted and uploaded again by
    any later step in the run that holds the artifact token -- an action in
    `verify-mcpb`, after `pip install -e` and `pytest` have run there. A job
    output cannot be.
    """
    assert _BUILD_MCPB.step(_DIGEST_STEP).id == "digest"
    assert "    outputs:\n" in _job_text("build-mcpb")
    assert re.search(
        r"^      sha256: \$\{\{ steps\.digest\.outputs\.sha256 \}\}$", _job_text("build-mcpb"), re.M
    )
    names = [step.name for step in _BUILD_MCPB.steps]
    assert names.index(_COMPILED_STEP) < names.index(_DIGEST_STEP) < names.index(_MCPB_UPLOAD_STEP)
    check = _step(_BUNDLE_CHECK_STEP)
    assert check.env["EXPECTED_SHA256"] == "${{ needs.build-mcpb.outputs.sha256 }}"
    assert check.if_ == _GO_IF
    order = [step.name for step in _STEPS]
    assert order.index(_DOWNLOAD_STEP) + 1 == order.index(_BUNDLE_CHECK_STEP)
    assert re.search(r"^    needs: \[.*\bbuild-mcpb\b.*\]$", _job_text("release"), re.M)


def test_the_release_accepts_the_bundle_build_mcpb_packed(tmp_path: Path):
    packed, _ = _two_bundles(tmp_path)
    (tmp_path / "goodreads-mcp.mcpb").write_bytes(packed)

    result = _run(
        _body(_BUNDLE_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": hashlib.sha256(packed).hexdigest()}
    )

    assert result.returncode == 0, result.stderr


def test_the_release_refuses_a_bundle_replaced_after_the_pack(tmp_path: Path):
    packed, replaced = _two_bundles(tmp_path)
    (tmp_path / "goodreads-mcp.mcpb").write_bytes(replaced)

    result = _run(
        _body(_BUNDLE_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": hashlib.sha256(packed).hexdigest()}
    )

    assert result.returncode == 1
    assert "::error::" in result.stderr
    assert hashlib.sha256(replaced).hexdigest() in result.stderr


def test_the_release_refuses_when_build_mcpb_recorded_no_digest(tmp_path: Path):
    """An output that did not resolve is empty, and empty must not match anything."""
    (tmp_path / "goodreads-mcp.mcpb").write_bytes(b"PK")

    result = _run(_body(_BUNDLE_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": ""})

    assert result.returncode == 1
    assert "no digest" in result.stderr


@pytest.mark.parametrize("names", [(), ("a.mcpb", "b.mcpb")], ids=["none", "two"])
def test_the_release_check_refuses_anything_but_exactly_one_bundle(tmp_path: Path, names: tuple[str, ...]):
    """A second `.mcpb` beside the checked one would be attached by `files: "*.mcpb"` unchecked."""
    for name in names:
        (tmp_path / name).write_bytes(b"PK")

    result = _run(
        _body(_BUNDLE_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": hashlib.sha256(b"PK").hexdigest()}
    )

    assert result.returncode == 1
    assert "::error::expected exactly one .mcpb" in result.stderr


# --------------------------------------------------------------------------
# PyPI (#153, #175)
# --------------------------------------------------------------------------


def _job_text(job: str) -> str:
    """One job's block of release.yml, from its key to the next job's."""
    blocks, _ = _workflow_steps.jobs(_RELEASE_TEXT)
    assert job in blocks, f"release.yml has no job named {job!r}"
    return "".join(f"{line}\n" for line in blocks[job])


def test_the_pypi_build_writes_where_the_upload_reads(tmp_path: Path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "uv", 'printf "%s\\n" "$@" > uv-args\n')

    result = _run(_BUILD_PYPI.body(_PYPI_BUILD_STEP), tmp_path, path_dirs=[stubs])

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "uv-args").read_text(encoding="utf-8").split() == ["build", "--out-dir", "dist"]
    assert _BUILD_PYPI.step(_PYPI_UPLOAD_STEP).with_["path"] == "dist/"
    assert _BUILD_PYPI.step(_PYPI_UPLOAD_STEP).with_["name"] == "pypi-dist"


def test_the_distributions_are_built_before_any_third_party_code_runs():
    """What Trusted Publishing signs is built in a job that ran nothing else (#175).

    `verify-mcpb` runs `pip install -e` and `uv run` on unpinned closures,
    either of which can rewrite goodreads_mcp/ in its checkout. The build
    lives in its own job with its own checkout, and the only things that run
    there before `uv build` are the checkout, the uv setup action and
    hatchling.
    """
    assert [step.uses.split("@")[0] for step in _BUILD_PYPI.steps] == [
        "actions/checkout",
        "astral-sh/setup-uv",
        "",
        "",
        "actions/upload-artifact",
    ]
    assert _BUILD_PYPI.run_step_names() == {_PYPI_BUILD_STEP, _PYPI_DIGEST_STEP}
    assert _BUILD_PYPI.steps[0].with_["persist-credentials"] == "false"
    job = _job_text("build-pypi")
    assert "    permissions:\n      contents: read\n" in job
    # Same gate as `release`: the two run together, never beside `prepare`.
    assert re.search(r"^    if: (.+)$", job, re.M).group(1) == re.search(
        r"^    if: (.+)$", _job_text("release"), re.M
    ).group(1)


def test_the_distributions_are_built_without_a_restored_cache():
    """`uv build` reads uv's cache, and the digest recorded afterwards cannot tell what went in.

    setup-uv's `enable-cache` defaults to `auto`, which restores a cache saved
    by an earlier run on the `schedule` and `workflow_dispatch` events this
    workflow runs on, so the build job has to say `false` itself.
    """
    (setup,) = [step for step in _BUILD_PYPI.steps if step.uses.startswith("astral-sh/setup-uv@")]
    assert setup.with_.get("enable-cache") == "false"


def test_a_failed_build_is_a_failed_release():
    """Nothing is tagged when a distribution, the bundle, the suite or the bundle's launch failed."""
    assert re.search(r"^    needs: \[(.+)\]$", _job_text("release"), re.M).group(1).split(", ") == [
        "build-pypi",
        "build-mcpb",
        "verify-mcpb",
    ]
    assert "    needs: build-mcpb\n" in _job_text("verify-mcpb")


def test_the_release_job_persists_no_credentials():
    """Its `contents: write` token reaches the tag push and the gates' API reads, nothing else (#175).

    actions/checkout writes the job token into .git/config unless told not to,
    where every later step could read it and push a tag or edit a release.
    No step here runs third-party code any more (see
    `test_no_job_that_can_write_the_repository_runs_code_from_pypi_or_npm`);
    the token stays off disk anyway.
    """
    assert _STEPS[0].uses.startswith("actions/checkout@")
    assert _STEPS[0].with_["persist-credentials"] == "false"
    assert _step(_TAG_STEP).env["GH_TOKEN"] == "${{ github.token }}"
    # The steps that hold a token, by name: adding one is a visible change here.
    holders = {step.name for step in _STEPS if "GH_TOKEN" in step.env}
    assert holders == {_DECIDE_STEP, _CHECKS_STEP, _VALIDATE_STEP, _TAG_STEP}
    assert {step.name for step in _STEPS if "GITHUB_TOKEN" in step.env} == {_PUBLISH_STEP}


def test_the_tag_push_carries_the_header_the_checkout_did_not_persist(tmp_path: Path):
    """The push authenticates the way actions/checkout would have: one header, one command."""
    log = tmp_path / "argv"
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "git", _recorder(log))

    result = _run(
        _body(_TAG_STEP), tmp_path, path_dirs=[stubs], env={"VERSION": "2026.10.0", "RESUME": "false", "GH_TOKEN": "s3cret"}
    )

    assert result.returncode == 0, result.stderr
    header = "AUTHORIZATION: basic " + base64.b64encode(b"x-access-token:s3cret").decode("ascii")
    pushes = [record[1:] for record in _argv(log) if "push" in record]
    assert pushes == [["-c", f"http.https://github.com/.extraheader={header}", "push", "origin", "refs/tags/2026.10.0"]]
    assert all("s3cret" not in field for record in _argv(log) for field in record if not field.startswith("http."))


def test_the_publish_job_runs_only_when_the_release_job_released():
    """Not on a dry run, a skipped month, or a refused version: only after a real release."""
    assert "      released: ${{ steps.publish.outcome == 'success' }}\n" in _RELEASE_TEXT
    assert _step(_PUBLISH_STEP).id == "publish"
    assert _step(_PUBLISH_STEP).if_ == _WRITE_IF
    assert [step.uses.split("@")[0] for step in _PUBLISH_PYPI.steps] == [
        "actions/download-artifact",
        "",
        "pypa/gh-action-pypi-publish",
    ]
    assert _PUBLISH_PYPI.step(_PYPI_DOWNLOAD_STEP).with_["name"] == "pypi-dist"
    assert "  publish-pypi:" in _RELEASE_TEXT
    job = _RELEASE_TEXT.split("  publish-pypi:\n", 1)[1]
    assert "    needs: [build-pypi, release]\n    if: needs.release.outputs.released == 'true'\n" in job


def _dist(tmp_path: Path, files: dict[str, bytes] | None = None) -> Path:
    """A `dist/` holding a wheel and an sdist, as `uv build` leaves it."""
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, data in (_BUILT if files is None else files).items():
        (dist / name).write_bytes(data)
    return dist


_BUILT = {
    "goodreads_mcp_ai-2026.10.0-py3-none-any.whl": b"PK wheel built by build-pypi",
    "goodreads_mcp_ai-2026.10.0.tar.gz": b"sdist built by build-pypi",
}


def _built_digest(tmp_path: Path) -> str:
    output = tmp_path / "github-output"
    _dist(tmp_path)
    result = _run(_BUILD_PYPI.body(_PYPI_DIGEST_STEP), tmp_path, github_output=output)
    assert result.returncode == 0, result.stderr
    shutil.rmtree(tmp_path / "dist")
    return _outputs(output)["sha256"]


def test_the_distributions_digest_is_a_job_output_the_publish_job_reads():
    """The digest crosses jobs as an output, fixed when `build-pypi` ends.

    `pypi-dist` is looked up by name, and any action `verify-mcpb` runs after
    its unpinned closures holds the artifact token that can delete it and
    upload another. A job output cannot be replaced that way.
    """
    assert _BUILD_PYPI.step(_PYPI_DIGEST_STEP).id == "digest"
    assert re.search(
        r"^    outputs:\n(?:      #.*\n)*      sha256: \$\{\{ steps\.digest\.outputs\.sha256 \}\}$",
        _job_text("build-pypi"),
        re.M,
    )
    names = [step.name for step in _BUILD_PYPI.steps]
    assert names.index(_PYPI_BUILD_STEP) < names.index(_PYPI_DIGEST_STEP) < names.index(_PYPI_UPLOAD_STEP)
    check = _PUBLISH_PYPI.step(_PYPI_CHECK_STEP)
    assert check.env["EXPECTED_SHA256"] == "${{ needs.build-pypi.outputs.sha256 }}"
    assert not check.if_, "a skipped check lets the publish go ahead unchecked"
    order = [step.name for step in _PUBLISH_PYPI.steps]
    assert order == [_PYPI_DOWNLOAD_STEP, _PYPI_CHECK_STEP, "Publish to PyPI"]
    assert _PUBLISH_PYPI.step(_PYPI_DOWNLOAD_STEP).with_["path"] == "dist/"


def test_the_publish_job_accepts_the_distributions_build_pypi_built(tmp_path: Path):
    expected = _built_digest(tmp_path)
    _dist(tmp_path)

    result = _run(_PUBLISH_PYPI.body(_PYPI_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": expected})

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "files",
    [
        {**_BUILT, "goodreads_mcp_ai-2026.10.0.tar.gz": b"sdist replaced after the build"},
        {**_BUILT, "goodreads_mcp_ai-2026.10.0-cp313-cp313-manylinux_x86_64.whl": b"PK extra"},
        {"goodreads_mcp_ai-2026.10.0-py3-none-any.whl": _BUILT["goodreads_mcp_ai-2026.10.0-py3-none-any.whl"]},
        {
            "goodreads_mcp_ai-2026.10.1-py3-none-any.whl": _BUILT["goodreads_mcp_ai-2026.10.0-py3-none-any.whl"],
            "goodreads_mcp_ai-2026.10.0.tar.gz": _BUILT["goodreads_mcp_ai-2026.10.0.tar.gz"],
        },
    ],
    ids=["changed", "added", "removed", "renamed"],
)
def test_the_publish_job_refuses_distributions_replaced_after_the_build(tmp_path: Path, files: dict[str, bytes]):
    expected = _built_digest(tmp_path)
    _dist(tmp_path, files)

    result = _run(_PUBLISH_PYPI.body(_PYPI_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": expected})

    assert result.returncode == 1
    assert "but build-pypi built " + expected in result.stderr


def test_the_publish_job_refuses_when_build_pypi_recorded_no_digest(tmp_path: Path):
    """An output that did not resolve is empty, and empty must not match anything."""
    _dist(tmp_path)

    result = _run(_PUBLISH_PYPI.body(_PYPI_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": ""})

    assert result.returncode == 1
    assert "no digest" in result.stderr


@pytest.mark.parametrize(
    ("workflow", "step"), [(_BUILD_PYPI, _PYPI_DIGEST_STEP), (_PUBLISH_PYPI, _PYPI_CHECK_STEP)], ids=["record", "check"]
)
def test_the_distributions_digest_refuses_an_empty_dist(tmp_path: Path, workflow, step):
    """An empty `dist/` has a digest too; it must not be recorded, or matched."""
    _dist(tmp_path, {})
    output = tmp_path / "github-output"

    result = _run(workflow.body(step), tmp_path, env={"EXPECTED_SHA256": "x"}, github_output=output)

    assert result.returncode == 1
    assert "::error::dist/ holds no distribution" in result.stderr
    assert _outputs(output) == {}


def test_the_distributions_digest_refuses_a_directory_in_dist(tmp_path: Path):
    """A directory's name alone is not its contents; it stops the check instead."""
    expected = _built_digest(tmp_path)
    _dist(tmp_path)
    (tmp_path / "dist" / "extra").mkdir()

    result = _run(_PUBLISH_PYPI.body(_PYPI_CHECK_STEP), tmp_path, env={"EXPECTED_SHA256": expected})

    assert result.returncode != 0


# --------------------------------------------------------------------------
# Clean up
# --------------------------------------------------------------------------


def test_the_cleanup_step_removes_every_bundle(tmp_path: Path):
    (tmp_path / "goodreads-mcp.mcpb").write_text("bundle\n", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("keep\n", encoding="utf-8")

    result = _run(_body(_CLEANUP_STEP), tmp_path)

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "goodreads-mcp.mcpb").exists()
    assert (tmp_path / "keep.txt").exists()


def test_the_cleanup_step_succeeds_when_there_is_nothing_to_clean(tmp_path: Path):
    """It runs on `always()`, including on the runs that never packed anything."""
    result = _run(_body(_CLEANUP_STEP), tmp_path)

    assert result.returncode == 0, result.stderr


# --------------------------------------------------------------------------
# A failed stage fails the step
#
# No job or step in release.yml sets `shell:`, so the runner hands each body to
# `bash -e` with no `pipefail`: a pipeline's status is its last stage's. Every
# step that pipes says `set -euo pipefail` itself, and these tests run the
# bodies under the runner's shell, so dropping that word turns one red. Where
# the last stage would succeed on an empty input, the failure upstream would
# otherwise be read as an answer: no files changed, an empty digest, a
# replaced bundle.
# --------------------------------------------------------------------------


# Lines of shell that hold a pipe, comments and `||` aside.
_PIPE = re.compile(r"(?<![|])\|(?![|])")


def _real(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        pytest.skip(f"{tool} is not installed")
    return path


def _failing_sha256sum(directory: Path) -> Path:
    """A `sha256sum` that cannot read any file it is named, as on a bad disk; stdin still works."""
    real = _real("sha256sum")
    stubs = directory / "sha-stub"
    stubs.mkdir()
    _write_stub(
        stubs,
        "sha256sum",
        'for arg in "$@"; do\n'
        '  case "$arg" in -|--) ;; *) echo "sha256sum: $arg: Input/output error" >&2; exit 1 ;; esac\n'
        "done\n"
        f'exec "{real}" "$@"\n',
    )
    return stubs


def test_every_step_that_pipes_sets_pipefail_itself():
    """The runner will not: a `shell:` anywhere would change that, so there is none."""
    assert not re.search(r"^\s*shell:", _RELEASE_TEXT, re.M), "a shell: key changes what the runner sets"
    jobs = re.findall(r"^  ([A-Za-z0-9_-]+):$", _RELEASE_TEXT.split("\njobs:\n", 1)[1], re.M)
    assert {"prepare", "release", "publish-registry"} <= set(jobs)
    for job in jobs:
        for step in _workflow_steps.Workflow(_RELEASE, job=job).steps:
            if step.run is None:
                continue
            code = [line for line in step.run.splitlines() if line.strip() and not line.strip().startswith("#")]
            if any(_PIPE.search(line) for line in code):
                assert code[0].strip() == "set -euo pipefail", f"{job}: {step.name!r} pipes without pipefail"


def test_a_failed_diff_stops_the_decision_instead_of_finding_no_change(tmp_path: Path):
    """`git diff | wc -l` counts 0 when git fails; that must not read as a quiet month."""
    work = _repo_with_remote(tmp_path)
    _git(work, "tag", "2026.9.0")
    _commit(work, "goodreads_mcp/server.py", "changed\n")
    real = _real("git")
    stubs = tmp_path / "git-stub"
    stubs.mkdir()
    _write_stub(
        stubs,
        "git",
        'if [ "$1" = diff ]; then echo "fatal: bad object 2026.9.0" >&2; exit 128; fi\n'
        f'exec "{real}" "$@"\n',
    )
    pages = _published("2026.9.0")
    result = _workflow_steps.run(
        _body(_DECIDE_STEP),
        work,
        path_dirs=[stubs, _releases_gh(work.parent, pages)],
        env={
            "FORCE": "",
            "GITHUB_STEP_SUMMARY": str(work / "summary"),
            "GH_TOKEN": "x",
            "GITHUB_REPOSITORY": "o/r",
            "RELEASED_TAGS": _RELEASED_TAGS,
        },
        github_output=work / "github_output",
    )

    assert result.returncode != 0
    assert "fatal: bad object" in result.stderr
    assert _outputs(work / "github_output") == {}
    assert not (work / "summary").exists()


def test_a_failed_check_runs_call_is_reported_as_itself(tmp_path: Path):
    """A failed `gh api` piped into `jq -s` is `[]`, which reads as "CI never ran"."""
    _real("jq")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _write_stub(stubs, "gh", 'echo "gh: HTTP 502: Bad Gateway" >&2\nexit 1\n')

    result = _run(
        _body(_CHECKS_STEP),
        tmp_path,
        path_dirs=[stubs],
        env={"GH_TOKEN": "x", "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "a" * 40, "REQUIRED_CHECK": "test"},
    )

    assert result.returncode != 0
    assert "HTTP 502" in result.stderr
    assert "no successful" not in result.stderr


@pytest.mark.parametrize(
    ("workflow", "step", "files"),
    [
        (_BUILD_MCPB, _DIGEST_STEP, {"goodreads-mcp.mcpb": b"PK"}),
        (_BUILD_PYPI, _PYPI_DIGEST_STEP, None),
    ],
    ids=["bundle", "distributions"],
)
def test_an_unreadable_file_records_no_digest(tmp_path: Path, workflow, step, files):
    """An empty or partial digest recorded here would be the one the publish job checks against."""
    if files is None:
        _dist(tmp_path)
    else:
        for name, data in files.items():
            (tmp_path / name).write_bytes(data)
    output = tmp_path / "github-output"

    result = _run(workflow.body(step), tmp_path, path_dirs=[_failing_sha256sum(tmp_path)], github_output=output)

    assert result.returncode != 0
    assert "Input/output error" in result.stderr
    assert _outputs(output) == {}


def test_an_unreadable_bundle_is_not_reported_as_a_replaced_one(tmp_path: Path):
    """An empty `actual` would print the tamper error for what is a read error."""
    (tmp_path / "goodreads-mcp.mcpb").write_bytes(b"PK")

    result = _run(
        _body(_BUNDLE_CHECK_STEP),
        tmp_path,
        path_dirs=[_failing_sha256sum(tmp_path)],
        env={"EXPECTED_SHA256": hashlib.sha256(b"PK").hexdigest()},
    )

    assert result.returncode != 0
    assert "Input/output error" in result.stderr
    assert "replaced" not in result.stderr


# --------------------------------------------------------------------------
# No silent gap
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("workflow", "executed"),
    [
        (_WORKFLOW, _EXECUTED),
        (_PREPARE, _PREPARE_EXECUTED),
        (_BUILD_PYPI, _BUILD_EXECUTED),
        (_BUILD_MCPB, _BUILD_MCPB_EXECUTED),
        (_VERIFY_MCPB, _VERIFY_MCPB_EXECUTED),
        (_PUBLISH_PYPI, _PUBLISH_PYPI_EXECUTED),
    ],
    ids=["release", "prepare", "build-pypi", "build-mcpb", "verify-mcpb", "publish-pypi"],
)
def test_every_run_step_in_the_release_workflow_is_executed_by_this_file(workflow, executed):
    """A new step must be run here, or listed here as deliberately not run."""
    present = workflow.run_step_names()
    assert present == executed, (
        f"release.yml job {workflow.job!r}'s run: steps and the set this file executes have diverged; "
        f"unrun: {sorted(present - executed)}, stale: {sorted(executed - present)}"
    )
