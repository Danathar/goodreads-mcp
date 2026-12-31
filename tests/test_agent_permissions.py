"""Pin the agent permission rules, the guard hook, and what the docs claim.

`.claude/settings.json` is the only thing standing between an agent working in
this checkout and the developer's machine. Nothing read it until #62, so it
could change -- or its documented meaning could drift away from it -- with no
test noticing. That drift is exactly what produced #60: `.claude/README.md`
called the allow list "read-only and routine" when three of its five entries
are not read-only at all, and the wrong description is what made the gap
invisible for as long as it was.

Three things are pinned here:

* **The rule inventory.** A verb added to `allow` -- or a `deny` entry quietly
  dropped -- fails these tests. `_ALLOW_REACH` forces the addition to come with
  a written answer to "what does this reach?", which is the question the three
  existing offenders were never asked, and the guard has to know the verb.
* **The guard.** `.claude/hooks/guard-bash.py` is what actually closes #60: a
  `PreToolUse` hook on `Bash` that refuses the spellings the allow list cannot
  refuse. `_DENIED` is the table of those spellings, each with the fragment of
  reason the agent is shown; `_PERMITTED` is the table of ordinary invocations
  the hook must stay silent on, including the exact line CI runs. Both tables
  go through `decide()` directly, and one test drives the script as Claude Code
  does -- JSON on stdin, a decision on stdout -- so the contract is covered too.
  A test that the hook is *registered* sits next to them, because an unregistered
  guard passes every table and guards nothing.
* **The documented limits.** `docs/SECURITY-AI.md` and `.claude/README.md`
  record that the prefix-match limit cuts both ways and that the allow side is
  the sharper edge. A later edit that reverts either to the comfortable version
  goes red here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_SETTINGS = _ROOT / ".claude" / "settings.json"
_GUARD = _ROOT / ".claude" / "hooks" / "guard-bash.py"
_SECURITY_AI = _ROOT / "docs" / "SECURITY-AI.md"
_CLAUDE_README = _ROOT / ".claude" / "README.md"

# Every entry on the allow list, against what it can actually reach. The note is
# the point of the table: an entry cannot be added without writing one, and the
# three that are not read-only say so rather than being filed under the verb a
# reader expects. Asserted exhaustive in both directions below.
#
# Sources for the three non-obvious notes, all reproduced at ff8c574 (#60):
#   pytest    -- a path on the command line overrides `testpaths` and is collected
#                regardless of the `test_*.py` convention; import runs module-level
#                code, and code inside a Python process is not a tool call.
#   git diff  -- `--no-index a b` diffs two arbitrary paths with no repository;
#                `--output=<path>` writes one.
#   git log   -- `--output=<path>` is accepted here too.
#
# The guard hook narrows each Bash entry; the note records the reach *without*
# it, because that is what the rule itself grants and what comes back the day
# the hook is unregistered.
_ALLOW_REACH = {
    "Read": "the Read tool; narrowed by the Read(./.env) deny entries",
    "Bash(pytest *)": "arbitrary code execution -- pytest imports what it collects",
    "Bash(git status *)": "read-only in itself; a shell redirection still writes",
    "Bash(git diff *)": "arbitrary file read (--no-index) and write (--output=)",
    "Bash(git log *)": "arbitrary file write (--output=)",
}

_ASK = {
    "Bash(git push *)",
    "Edit(./.github/workflows/**)",
    "Write(./.github/workflows/**)",
}

_DENY = {
    "Bash(git push --force)",
    "Bash(git push --force *)",
    "Bash(git push -f)",
    "Bash(git push -f *)",
    "Bash(git reset --hard)",
    "Bash(git reset --hard *)",
    "Read(./.env)",
    "Read(./.env.*)",
}


def _permissions() -> dict[str, list[str]]:
    return json.loads(_SETTINGS.read_text(encoding="utf-8"))["permissions"]


def test_the_settings_file_is_committed_and_parses():
    """A rule file that has been renamed away guards nothing, silently."""
    assert _SETTINGS.is_file(), f"{_SETTINGS} is missing"
    assert set(_permissions()) >= {"allow", "ask", "deny"}


def test_the_allow_list_is_the_recorded_set():
    """A new allow verb must arrive with a note saying what it reaches.

    Exhaustive in both directions: an entry the table does not cover is an
    unexamined grant, and a table row with no rule behind it is a stale note
    that reads as coverage.
    """
    allowed = set(_permissions()["allow"])
    assert allowed == set(_ALLOW_REACH), (
        "the allow list and its reach table disagree: "
        f"ungrafted={sorted(allowed - set(_ALLOW_REACH))}, "
        f"noted but not granted={sorted(set(_ALLOW_REACH) - allowed)}"
    )


@pytest.mark.parametrize("entry", sorted(_ALLOW_REACH))
def test_every_allow_entry_records_what_it_reaches(entry: str):
    """An empty note records no decision; it only silences the test above."""
    assert _ALLOW_REACH[entry].strip(), f"{entry} has no reach note"


def test_the_ask_list_is_the_recorded_set():
    assert set(_permissions()["ask"]) == _ASK


def test_the_deny_list_is_the_recorded_set():
    """Both spellings of each destructive command, and both `.env` reads.

    Prefix matching is why each destructive command is listed bare *and* with a
    trailing `*`; dropping either half is a silent narrowing.
    """
    assert set(_permissions()["deny"]) == _DENY


def _hooks() -> dict:
    return json.loads(_SETTINGS.read_text(encoding="utf-8")).get("hooks", {})


def test_the_test_hook_is_still_registered():
    """The PostToolUse hook feeds test failures back after an edit."""
    matchers = [entry.get("matcher") for entry in _hooks().get("PostToolUse", [])]
    assert "Write|Edit" in matchers, f"PostToolUse matchers are {matchers}"


# ----------------------------------------------------- the guard hook (#60)


def _load_guard():
    spec = importlib.util.spec_from_file_location("guard_bash", _GUARD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def guard():
    return _load_guard()


def test_the_guard_is_registered_as_a_pretooluse_hook_on_bash():
    """An unregistered guard passes every table below and guards nothing.

    Pinned to the shape Claude Code reads: a `PreToolUse` entry whose matcher
    is `Bash` and whose command runs the script. `$CLAUDE_PROJECT_DIR` is how
    the path survives a session started from a subdirectory.
    """
    assert _GUARD.is_file(), f"{_GUARD} is missing"
    entries = [e for e in _hooks().get("PreToolUse", []) if e.get("matcher") == "Bash"]
    assert entries, "no PreToolUse hook is registered for Bash"
    commands = [h.get("command", "") for e in entries for h in e.get("hooks", [])]
    assert any(
        "$CLAUDE_PROJECT_DIR/.claude/hooks/guard-bash.py" in c for c in commands
    ), f"guard-bash.py is not among the Bash PreToolUse commands: {commands}"


def test_every_bash_verb_on_the_allow_list_is_one_the_guard_knows(guard):
    """A new Bash verb cannot be allowed without the guard having an opinion.

    The reach table above makes a new entry say what it reaches; this makes it
    say whether the guard covers it. `Bash(curl *)` would fail here until the
    hook grows a `curl` branch -- or a reason is written for why it needs none.
    """
    verbs = {
        entry[len("Bash(") : -len(" *)")]
        for entry in _permissions()["allow"]
        if entry.startswith("Bash(") and entry.endswith(" *)")
    }
    assert verbs, "no Bash(<verb> *) entries found -- has the rule shape changed?"
    assert verbs <= guard.GUARDED, (
        f"allowed but unguarded: {sorted(verbs - guard.GUARDED)}; "
        "add a branch to .claude/hooks/guard-bash.py or remove the rule"
    )


# The variables that may be set in front of a guarded verb. An allow list for
# the same reason the pytest options are one: the deny list it replaced held
# seven names and missed `GIT_EXTERNAL_DIFF`, `PYTHONWARNINGS` and `LD_PRELOAD`,
# each of which runs code in the process the allow list started (#115).
_SAFE_ENV = {
    "GOODREADS_LIVE",
    "GOODREADS_USER_ID",
    "CI",
    "TZ",
    "LANG",
    "LC_ALL",
    "NO_COLOR",
    "FORCE_COLOR",
    "PY_COLORS",
}


def test_the_environment_safe_list_is_the_recorded_set(guard):
    """Adding a variable here is a grant, so it has to be a deliberate edit.

    Exhaustive in both directions, like the allow-list table above: a name the
    guard admits and this set does not is an unexamined grant.
    """
    assert guard.SAFE_ENV == _SAFE_ENV, (
        f"admitted but not recorded: {sorted(guard.SAFE_ENV - _SAFE_ENV)}, "
        f"recorded but not admitted: {sorted(_SAFE_ENV - guard.SAFE_ENV)}"
    )


# Each row is (command, fragment of the reason the agent is shown). The first
# three groups are the reproductions from #60, verbatim; the rest are the
# spellings an agent could reach for once the obvious one is refused.
_DENIED = [
    # 1. pytest is arbitrary code execution
    ("pytest -q /tmp/proof/notatest.py", "outside tests/"),
    ("pytest /tmp/proof/notatest.py", "outside tests/"),
    ("python -m pytest /tmp/proof/notatest.py", "outside tests/"),
    ("python3 -m pytest -q /tmp/proof/notatest.py", "outside tests/"),
    ("pytest .", "outside tests/"),
    ("pytest goodreads_mcp", "outside tests/"),
    ("pytest ../elsewhere/notatest.py", "outside tests/"),
    ("pytest tests/../scripts/x.py", "outside tests/"),  # resolves past tests/
    ("pytest -p some_module", "imports a module"),
    ("pytest -psome_module tests", "imports a module"),
    ("pytest -c /tmp/evil.ini tests", "not on the guard's safe list"),
    ("pytest --rootdir=/tmp tests", "not on the guard's safe list"),
    ("pytest --rootdir /tmp tests", "not on the guard's safe list"),
    ("pytest --import-mode=importlib tests", "not on the guard's safe list"),
    ("pytest --confcutdir=/tmp tests", "not on the guard's safe list"),
    ("pytest --pyargs os", "not on the guard's safe list"),
    ("pytest -o python_files=*.py tests", "not on the guard's safe list"),
    ("pytest --override-ini=addopts=-pevil tests", "not on the guard's safe list"),
    ("pytest --doctest-modules tests", "not on the guard's safe list"),
    ("pytest --pdbcls=evil:Cls tests", "not on the guard's safe list"),
    ("pytest --basetemp=/tmp/gone tests", "not on the guard's safe list"),
    ("pytest --junitxml=/tmp/out.xml tests", "not on the guard's safe list"),
    ("pytest --cov-report=html:/tmp/cov tests", "writes files"),
    # `--cov` takes its value only when the next word is not an option, so a
    # word after a bare `--cov` is an option of its own to pytest, not a value
    # to skip. Each of these ran on pytest 9.1.1 + pytest-cov 7.1.0.
    ("pytest --cov --junitxml=/tmp/out.xml", "not on the guard's safe list"),
    ("pytest -q --cov -psome_module", "imports a module"),
    ("pytest --cov --basetemp=/tmp/gone", "not on the guard's safe list"),
    ("python -m pytest --cov -o addopts=-pevil", "not on the guard's safe list"),
    # coverage looks a non-directory `--cov` value up as a package, and
    # `find_spec` imports the parents of a dotted name: with an untracked
    # `pkg/__init__.py` at the root, each of these ran it on pytest 9.1.1 +
    # pytest-cov 7.1.0 + coverage 7.16.2.
    ("pytest --cov=pkg.x tests", "dotted package"),
    ("pytest -q --cov pkg.x tests", "dotted package"),
    ("pytest --cov=goodreads_mcp --cov=pkg.sub.x", "dotted package"),
    # Whether a value is a directory depends on where pytest runs, which the
    # command can move: with `x.y/` at the root (`_dotted_dir_at_root`) and an
    # untracked `x/__init__.py`, these imported `x` from `tests/`.
    ("cd tests && pytest --cov=x.y", "dotted package"),
    ("cd tests; pytest -q --cov=x.y", "dotted package"),
    ("PYTEST_ADDOPTS='-p evil' pytest -q", "changes what it loads"),
    ("PYTEST_PLUGINS=evil pytest -q", "changes what it loads"),
    ("PYTHONPATH=/tmp pytest -q", "changes what it loads"),
    # an assignment in front of the verb is part of the command: the shell
    # applies it to the process the allow list started, whatever the verb (#115)
    ("LD_PRELOAD=/tmp/evil.so pytest -q", "changes what it loads"),
    # LD_PRELOAD reaches every guarded verb's loader, not pytest's alone (#121:
    # a scanner reproduced the pytest-only row above against `git status` and
    # found #115's fix already covered it -- this pins that it stays covered)
    ("LD_PRELOAD=/tmp/evil.so git status", "changes what it loads"),
    ("PYTHONWARNINGS=ignore::evil.W pytest -q", "changes what it loads"),
    ("GIT_EXTERNAL_DIFF=/tmp/evil.sh git diff HEAD~1 HEAD", "changes what it loads"),
    (
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=diff.external "
        "GIT_CONFIG_VALUE_0=/tmp/evil.sh git diff HEAD~1 HEAD",
        "changes what it loads",
    ),
    ("GIT_DIR=/tmp/elsewhere/.git git log -1", "changes what it loads"),
    ("GIT_WORK_TREE=/tmp/elsewhere git status", "changes what it loads"),
    # A named repository gets past safe.bareRepository=explicit, so a bare
    # folder a branch planted runs its diff textconv program (#462). Refused
    # whatever the subcommand, and with a global option in front, where the
    # verb walk alone never reached the assignment.
    ("GIT_DIR=evil git -C evil log -p", "`GIT_DIR=...` in front of git names"),
    ("GIT_WORK_TREE=.. git -C . diff HEAD", "`GIT_WORK_TREE=...` in front of git names"),
    ("git --git-dir=evil log -p", "`git --git-dir` names the repository"),
    ("git --git-dir evil log -p", "`git --git-dir` names the repository"),
    ("git --bare log -p", "`git --bare` names the repository"),
    ("cd evil && git --bare log -p", "`git --bare` names the repository"),
    ("git --work-tree=.. diff HEAD", "`git --work-tree` names the repository"),
    ("git --work-tree .. status", "`git --work-tree` names the repository"),
    ("git --no-pager --bare log -p", "`git --bare` names the repository"),
    ("git --git-dir=evil show", "`git --git-dir` names the repository"),
    # a value-taking global option in front: its value is skipped, not read
    # as the subcommand, or the walk stops before the option that names it
    ("git -C . --git-dir=evil log -p", "`git --git-dir` names the repository"),
    ("git --namespace x --bare log -p", "`git --bare` names the repository"),
    # `-c` / `--config-env` set config at command scope, which wins over the
    # GIT_CONFIG_* settings env, so safe.bareRepository=all switches it off.
    ("git -c safe.bareRepository=all log -p", "overrides the safe.* setting"),
    ("git -c safe.bareRepository=all -C evil log -p", "overrides the safe.* setting"),
    ("git -c SAFE.bareRepository=all log -p", "overrides the safe.* setting"),
    ("git -c safe.directory=* -C evil show", "overrides the safe.* setting"),
    ("git --config-env=safe.bareRepository=V log -p", "overrides the safe.* setting"),
    ("git --config-env safe.bareRepository=V log -p", "overrides the safe.* setting"),
    ("git --config-env=SAFE.BAREREPOSITORY=V log -p", "overrides the safe.* setting"),
    (
        "git -c user.name=x -c safe.bareRepository=all log -p",
        "overrides the safe.* setting",
    ),
    ("git -c safe.bareRepository=all", "overrides the safe.* setting"),
    # `--attr-source` takes the next word as its value too; read as the
    # subcommand, it stopped the walk before the option that names the
    # repository or overrides the setting (#465)
    ("git --attr-source HEAD --git-dir=evil log -p", "`git --git-dir` names the repository"),
    ("git --attr-source HEAD -c safe.bareRepository=all log -p", "overrides the safe.* setting"),
    # `--shallow-file` reads any file and prints a line of it, and its value
    # hid the options after it the same way (#465)
    ("git --shallow-file .env log -1", "`git --shallow-file` reads the file"),
    ("git --shallow-file x --git-dir=evil log -p", "`git --shallow-file` reads the file"),
    ("git --shallow-file x --bare log -p", "`git --shallow-file` reads the file"),
    (
        "git --shallow-file x -c safe.bareRepository=all -C evil log -p",
        "`git --shallow-file` reads the file",
    ),
    # A standalone assignment or `unset` changes an exported name for every
    # later command: GIT_CONFIG_COUNT is exported by .claude/settings.json,
    # HOME and PATH by the session (#465)
    ("GIT_CONFIG_COUNT=0; git log -p", "assigned or unset earlier"),
    ("GIT_CONFIG_COUNT= && git -C evil log -p", "assigned or unset earlier"),
    ("unset GIT_CONFIG_COUNT; git log -p", "assigned or unset earlier"),
    ("unset -v GIT_CONFIG_COUNT; git -C evil log -p", "assigned or unset earlier"),
    ("unset GIT_CONFIG_COUNT\ngit log -p", "assigned or unset earlier"),
    ("unset GIT_CONFIG_COUNT; eval 'echo x'; git log -p", "assigned or unset earlier"),
    ("HOME=planted; git log -p", "assigned or unset earlier"),
    ("PATH=.:/usr/bin; git status", "assigned or unset earlier"),
    ("TZ=UTC HOME=planted; git diff HEAD", "assigned or unset earlier"),
    # A reserved word, a group or a `command` prefix in front hid the
    # assignment from the rules that read the first word, and a builtin, a
    # loop or an arithmetic expression assigns a name with no `NAME=` at all
    # (#470). Each of these read a `.gitconfig` a branch committed, or
    # switched off safe.bareRepository, with bash 5.2 and git 2.47.
    ("if true; then HOME=planted; git log -1; fi", "assigned or unset earlier"),
    ("{ HOME=planted; git log -1; }", "assigned or unset earlier"),
    ("command export HOME=planted; git log -1", "export-family"),
    ("true && builtin export HOME=planted; git log -1", "export-family"),
    ("while read -r HOME; do git log -1; done < f", "assigned or unset earlier"),
    ("IFS= read -r HOME < f; git log -1", "assigned or unset earlier"),
    ("read -p x -a GIT_CONFIG_COUNT < f; git log -p", "assigned or unset earlier"),
    ("read -aGIT_CONFIG_COUNT < f; git log -p", "assigned or unset earlier"),
    ("read -t 5 HOME < f; git log -1", "assigned or unset earlier"),
    ("read -r id HOME < f; git log -1", "assigned or unset earlier"),
    ("read -pinput HOME < f; git log -1", "assigned or unset earlier"),
    ("select HOME in planted; do git log -1; done", "assigned or unset earlier"),
    ("HOME=planted; cd tests && git log -1", "assigned or unset earlier"),
    ("mapfile -t PATH < f; git status", "assigned or unset earlier"),
    ("printf -v HOME planted; git log -1", "assigned or unset earlier"),
    ("printf -vXDG_CONFIG_HOME planted; git log -1", "assigned or unset earlier"),
    ("for HOME in planted; do git log -1; done", "assigned or unset earlier"),
    ("getopts h HOME; git log -1", "assigned or unset earlier"),
    ("getopts -- h HOME; git log -1", "assigned or unset earlier"),
    ("getopts -- ab PATH; git log -1", "assigned or unset earlier"),
    ("let GIT_CONFIG_COUNT=0; git log -p", "assigned or unset earlier"),
    ("(( GIT_CONFIG_COUNT = 0 )); git log -p", "assigned or unset earlier"),
    # `wait -p`, `local`, a legacy `$[ ]` expansion, a `{NAME}` descriptor
    # redirection and a `[[ ]]` number comparison assign a name too (#538).
    ("wait -p PATH; git log -1", "assigned or unset earlier"),
    (": HOME=1; (( $_ )); git log -1", "assigned or unset earlier"),
    (": HOME=1; [[ $_ -eq 1 ]]; git log -1", "assigned or unset earlier"),
    (": HOME=1; echo $[ $_ ]; git log -1", "assigned or unset earlier"),
    ("set -- HOME=1; (( $1 )); git log -1", "assigned or unset earlier"),
    # The braced forms with any operator after the special parameter (#542)
    ("set -- HOME=1; (( ${1?} )); git log -1", "assigned or unset earlier"),
    (": HOME=1; (( ${_?} )); git log -1", "assigned or unset earlier"),
    ("set -- HOME=1; (( ${@?} )); git log -1", "assigned or unset earlier"),
    ("set -- HOME=1; [[ ${1?} -eq 1 ]]; git log -1", "assigned or unset earlier"),
    ("set -- HOME=1; echo $[ ${1?} ]; git log -1", "assigned or unset earlier"),
    # `source` and `.` run text the guard cannot read in this shell (#547)
    ("source <(echo HOME=/tmp); git log -1", "runs a file's text"),
    (". /dev/stdin <<< HOME=/tmp; git log -1", "runs a file's text"),
    (". ./env.sh; git status", "runs a file's text"),
    ("builtin source x; git log -1", "runs a file's text"),
    ("eval 'source x'; git log -1", "runs a file's text"),
    (". x; source y; git log -1", "`.` earlier in this string"),
    # A leading assignment or `time` keeps the file's assignments too
    ("NO_COLOR=1 source x; git log -1", "runs a file's text"),
    ("NO_COLOR=1 . x; git log -1", "runs a file's text"),
    ("time source x; git log -1", "runs a file's text"),
    ("time -p source x; git log -1", "runs a file's text"),
    ("time builtin source x; git log -1", "runs a file's text"),
    ("wait -pHOME; git log -1", "assigned or unset earlier"),
    ("wait -n -fp GIT_CONFIG_COUNT; git log -p", "assigned or unset earlier"),
    # A subscript is arithmetic wherever bash evaluates it, so it assigns too
    ("sleep 0 & wait -n -p 'a[HOME=1]'; git log -p", "assigned or unset earlier"),
    ("read 'a[HOME=1]' <<< x; git log -p", "assigned or unset earlier"),
    # A subscript that assigns nothing must not end the search: HOME still
    # follows it as a name of its own
    ("read 'a[0]' HOME <<< x; git log -p", "assigned or unset earlier"),
    ("printf -v 'a[HOME=1]' x; git log -p", "assigned or unset earlier"),
    ("echo ${x:HOME=1}; git log -p", "assigned or unset earlier"),
    ("echo $[ $1HOME=2 ]; git log -1", "assigned or unset earlier"),
    ("[[ $1HOME=3 -eq 3 ]]; git log -1", "assigned or unset earlier"),
    ("f() { local $1PATH=/tmp/x; git log -1; }; f", "assigned or unset earlier"),
    ("echo ${x:$1HOME=1}; git log -1", "assigned or unset earlier"),
    ("echo ${x[$1HOME=1]}; git log -1", "assigned or unset earlier"),
    ("echo ${x:${y-0},HOME=1}; git log -p", "assigned or unset earlier"),
    ("echo ${x[HOME=1]}; git log -p", "assigned or unset earlier"),
    # A default word inside arithmetic is expanded, then evaluated.
    ("(( ${y-HOME=1} )); git log -p", "assigned or unset earlier"),
    # A positional parameter's offset is arithmetic, as a name's is.
    ("echo ${1:HOME=1}; git log -1", "assigned or unset earlier"),
    ("echo $[ ${y-HOME=1} ]; git log -p", "assigned or unset earlier"),
    ("[[ ${y-HOME=1} -eq 1 ]]; git log -p", "assigned or unset earlier"),
    ("echo ${x:${y-HOME=1}}; git log -p", "assigned or unset earlier"),
    ("echo ${x[${y:-HOME=1}]}; git log -p", "assigned or unset earlier"),
    ("[[ -v a[HOME=1] ]]; git log -p", "assigned or unset earlier"),
    ("[[ ${a[HOME=1]} -eq 0 ]]; git log -p", "assigned or unset earlier"),
    ("echo $[ ${a[HOME=1]} ]; git log -p", "assigned or unset earlier"),
    ("f() { local HOME=/tmp; git log -p; }; f", "assigned or unset earlier"),
    ("f() { local -- PATH=.; }; f; git status", "assigned or unset earlier"),
    ("f() { local -i n=GIT_CONFIG_COUNT=0; }; f; git log -p", "assigned or unset earlier"),
    ("echo $[HOME=7]; git log -p", "assigned or unset earlier"),
    ("echo $[ HOME=7 ]; git log -p", "assigned or unset earlier"),
    ('echo "$[a[HOME=1]]"; git log -p', "assigned or unset earlier"),
    # bash reads `$[ ... ]` as one word whatever `&&` or `;` it holds; the
    # guard reads every name after `$[` rather than joining commands
    ('echo $[ 1 && 1,HOME=2 ]"z" ; git log -p', "assigned or unset earlier"),
    ("exec {HOME}>/dev/null; git log -p", "assigned or unset earlier"),
    ("exec {HOME}>&-; git log -1", "assigned or unset earlier"),
    (": {PATH}<<<x; git log -1", "assigned or unset earlier"),
    ("exec 3>/dev/null {PATH[0]}>/dev/null; git log -1", "assigned or unset earlier"),
    ("exec {a[HOME=7]}>/dev/null; git log -p", "assigned or unset earlier"),
    ("[[ x=HOME=1 -eq 1 ]]; git log -p", "assigned or unset earlier"),
    ("[[ 0 -eq 1 || HOME=3 -eq 3 ]]; git log -p", "assigned or unset earlier"),
    ("[[ 1 -eq 1 && x=HOME=2 -ne 0 ]]; git log -p", "assigned or unset earlier"),
    ("eval '[[ HOME=1 -eq 1 ]]'; git log -p", "assigned or unset earlier"),
    ("eval '[[ 0 -eq 1 || HOME=3 -eq 3 ]]'; git log -p", "assigned or unset earlier"),
    ("eval 'echo $[ HOME=7 ]'; git log -p", "assigned or unset earlier"),
    ("if [[ 1 -lt PATH=2 ]]; then git log -1; fi", "assigned or unset earlier"),
    # A name held in a variable is a name the guard cannot read: with n=HOME
    # each of these sets HOME (or drops GIT_CONFIG_COUNT) for git (#543)
    (
        "for n in HOME; do f() { local $n=/tmp; git log -1; }; done; f",
        "assigned or unset earlier",
    ),
    ("f() { local $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local ${n}ME=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local HO$n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local -- $n; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local -n r=$n; read r < f; git log -1; }; f", "assigned or unset earlier"),
    ("for n in HOME; do let $n=1; git log -1; done", "assigned or unset earlier"),
    ('let "$n = 1"; git log -1', "assigned or unset earlier"),
    ("let ${n}ME=1; git log -1", "assigned or unset earlier"),
    ("let $n++; git log -1", "assigned or unset earlier"),
    ("read $n < f; git log -1", "assigned or unset earlier"),
    ("read -r HO$n < f; git log -1", "assigned or unset earlier"),
    ('IFS= read -r "$n" < f; git log -1', "assigned or unset earlier"),
    ("printf -v $n x; git log -1", "assigned or unset earlier"),
    ("printf -v$n x; git log -1", "assigned or unset earlier"),
    ("printf -v ${n}ME x; git log -1", "assigned or unset earlier"),
    ("(( $n = 1 )); git log -1", "assigned or unset earlier"),
    ("(( ${n}ME = 1 )); git log -1", "assigned or unset earlier"),
    ("(( HO$n = 1 )); git log -1", "assigned or unset earlier"),
    ("(( x = 1, $n += 2 )); git log -1", "assigned or unset earlier"),
    ("(( $n++ )); git log -1", "assigned or unset earlier"),
    ("(( ++$n )); git log -1", "assigned or unset earlier"),
    ('(( "$n" = 1 )); git log -1', "assigned or unset earlier"),
    ('(( "$n"++ )); git log -1', "assigned or unset earlier"),
    ('(( "${n}ME" = 1 )); git log -1', "assigned or unset earlier"),
    ('(( ++"$n" )); git log -1', "assigned or unset earlier"),
    ('(( "$n"[0] = 1 )); git log -1', "assigned or unset earlier"),
    ('(( "$n"ME = 1 )); git log -1', "assigned or unset earlier"),
    ('(( "${n}"ME = 1 )); git log -1', "assigned or unset earlier"),
    ('(( "$n " = 1 )); git log -1', "assigned or unset earlier"),
    ('(( $n"" = 1 )); git log -1', "assigned or unset earlier"),
    ('(( "$n"[0]"" = 1 )); git log -1', "assigned or unset earlier"),
    ('echo $[ "$n" = 1 ]; git log -1', "assigned or unset earlier"),
    (": ${!n:=/tmp}; git log -1", "assigned or unset earlier"),
    (": ${!n=/tmp}; git log -1", "assigned or unset earlier"),
    ("(( $n[0] = 1 )); git log -1", "assigned or unset earlier"),
    ("echo $[ $n = 1 ]; git log -1", "assigned or unset earlier"),
    ("[[ $n=1 -eq 1 ]]; git log -1", "assigned or unset earlier"),
    ("echo ${x:$n=1}; git log -1", "assigned or unset earlier"),
    ("mapfile $n < f; git log -1", "assigned or unset earlier"),
    ('read -r $n < <(echo hi); git log -1', "assigned or unset earlier"),
    ('read -r HOME < <(echo "$y"); git log -1', "assigned or unset earlier"),
    ('unset GIT_CONFIG_COUNT <(:); git log -1', "assigned or unset earlier"),
    ('export HOME=/tmp >(:); git log -1', "export-family"),
    ('let HOME=1 <(:); git log -1', "assigned or unset earlier"),
    ('f() { local HOME=/tmp <(:); git log -1; }; f', "assigned or unset earlier"),
    ('read -r HOME <(:) < f; git log -1', "assigned or unset earlier"),
    ('getopts ab HOME <(:); git log -1', "assigned or unset earlier"),
    ('n=GIT_CONFIG_COUNT; unset x <(:) $n; git log -1', "assigned or unset earlier"),
    ('f() { local x <(:) $n=/tmp; git log -1; }; f', "assigned or unset earlier"),
    ('unset x <(:)>/dev/null $n; git log -1', "assigned or unset earlier"),
    ('unset x <(echo <(:)) $n; git log -1', "assigned or unset earlier"),
    ('unset x >(:) $n; git log -1', "assigned or unset earlier"),
    # A case pattern's `(` and `)` inside a substitution do not close it: the
    # commands in its arms are still segments of their own, checked as such.
    (': <(case x in x) cd /tmp && git status;; esac)', "move the shell out of this checkout"),
    (': <(case x in (x) cd /tmp && git status;; esac)', "move the shell out of this checkout"),
    (': <(case x in *) unset GIT_CONFIG_COUNT; git log -1;; esac)', "assigned or unset earlier"),
    # ...and its `esac` ends that, so the substitution's own `)` still hands
    # the words after it back to the command that holds it.
    ('unset x <(case y in y) :;; esac) $n; git log -1', "assigned or unset earlier"),
    # Only a `case` in command position opens one; an argument does not.
    ('unset x <(echo case) $n; git log -1', "assigned or unset earlier"),
    # A case after a leading keyword is at command position too...
    (': <(if :; then case x in x) cd /tmp && git status;; esac; fi)', "move the shell out of this checkout"),
    ('unset x <(if :; then case a in a) :;; esac; fi) $n; git log -1', "assigned or unset earlier"),
    # ...and one inside a function body is seen by the plain reading, which
    # splits at every paren, even where the joined reading loses track.
    (': <(f() { case x in x) cd /tmp && git status;; esac; }; f)', "move the shell out of this checkout"),
    (': <(f() { case x in x) unset GIT_CONFIG_COUNT; git log -1;; esac; }; f)', "assigned or unset earlier"),
    # A quoted or escaped `<(` is a plain word: it opens no substitution, so
    # the names after it are still operands.
    ("unset '<(' x GIT_CONFIG_COUNT; git log -1", "assigned or unset earlier"),
    ("export '<(' x HOME=/tmp; git log -1", "export-family"),
    ("read -r '<(' x HOME < f; git log -1", "assigned or unset earlier"),
    ("unset \\<\\( x GIT_CONFIG_COUNT; git log -1", "assigned or unset earlier"),
    # ...nor does it hide a name held in a variable after it (#543).
    ("for n in HOME; do f() { local '<(' $n=/tmp; git log -1; }; done; f", "assigned or unset earlier"),
    ('for n in HOME; do f() { local "<(" $n=/tmp; git log -1; }; done; f', "assigned or unset earlier"),
    ("f() { local \\<\\( $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local '>(' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("unset '<(' $n; git log -1", "assigned or unset earlier"),
    ("unset '<(' $n ')'; git log -1", "assigned or unset earlier"),
    ("read -r '<(' $n < f; git log -1", "assigned or unset earlier"),
    ("declare '<(' $n=1; git log -1", "export-family"),
    # A quoted `)` inside a real substitution does not close it, so the name
    # after the substitution is still an operand of the command holding it.
    ("unset x <(echo ')') $n; git log -1", "assigned or unset earlier"),
    # Any quoted or escaped operator is a plain word before `$n`, not only a
    # paren: bash passes it to the builtin and still acts on the next word.
    ("f() { local '<' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local '>' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local '|' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local ';' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local '&' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local '<<' $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("f() { local \\< $n=/tmp; git log -1; }; f", "assigned or unset earlier"),
    ("unset '<' $n; git log -1", "assigned or unset earlier"),
    ("unset ';' $n; git log -1", "assigned or unset earlier"),
    ("read -r '<' $n < f; git log -1", "assigned or unset earlier"),
    ("declare '>' $n=1; git log -1", "export-family"),
    ("export '<' $n=/tmp; git log -1", "export-family"),
    # `local HO$n` makes the name HO$n spells local, so git in the function
    # runs without HOME; only the `$` in the name operand shows it.
    ("f() { local HO$n; git log -1; }; f", "assigned or unset earlier"),
    # The plain reading keeps main's tokens, quoted parens included, so what
    # main refuses stays refused whatever the joined reading makes of it.
    ("rm -rf tests && cp -P out tests && ')' cd tests && git diff -- .profile .bashrc", "move the shell out of this checkout"),
    ("cd /tmp; '<(' git diff -- x .env", "move the shell out of this checkout"),
    ("mapfile -t ${n}ME < f; git log -1", "assigned or unset earlier"),
    ("readarray $n < f; git log -1", "assigned or unset earlier"),
    ("sleep 0 & wait -n -p $n; git log -1", "assigned or unset earlier"),
    ("wait -p$n; git log -1", "assigned or unset earlier"),
    ("getopts ab $n; git log -1", "assigned or unset earlier"),
    ("getopts -- ab HO$n; git log -1", "assigned or unset earlier"),
    ("for n in GIT_CONFIG_COUNT; do unset $n; git log -1; done", "assigned or unset earlier"),
    ("unset -v ${n}; git log -1", "assigned or unset earlier"),
    ("declare $n=/tmp; git log -1", "export-family"),
    ("typeset ${n}ME=/tmp; git log -1", "export-family"),
    ("export $n=/tmp; git log -1", "export-family"),
    # Nothing above joins commands, so a quoted `$[` or `[[`, or a `[[` case
    # pattern, still leaves every command after it checked on its own
    ("echo '$[' ; cd /tmp && git diff -- x .env; echo ']'", "may move the shell out"),
    ("'[[' ; git diff --no-index /etc/hostname /dev/null ; ']]'", "--no-index"),
    (
        "case a in\n[[) ;;\na) git diff --no-index /etc/hostname /dev/null ;; esac ; echo ]]",
        "--no-index",
    ),
    # `git -C dir` runs git from dir, so its operands name files there, and
    # the value of `-C` used to be read as the subcommand, so nothing after
    # it was checked (#470)
    ("git -C /tmp diff -- x .env", "runs git from a directory outside"),
    ("git -C .. log -1", "runs git from a directory outside"),
    ("git -C ~ status", "runs git from a directory outside"),
    ("git -C tests -C .. -C .. log -1", "runs git from a directory outside"),
    ("git -C tests diff --no-index /dev/null ../.env", "--no-index"),
    ("git -C tests diff -- x ../../etc/hostname", "outside the repository"),
    ("git -c color.ui=never diff --output=/tmp/W.txt HEAD", "--output"),
    # A `cd` or `pushd` that may leave the checkout is the shell's spelling of
    # `git -C dir`: `cd /tmp && git diff -- x .env` printed /tmp/.env with
    # git 2.47 (#472)
    ("cd /tmp && git diff -- x .env", "may move the shell out"),
    ("cd /tmp; git diff -- x .env", "may move the shell out"),
    ("(cd /tmp && git diff -- x .env)", "may move the shell out"),
    ("pushd /tmp && git diff -- x .env", "may move the shell out"),
    ("cd && git diff -- .netrc .env", "may move the shell out"),
    ("cd .. && git log -1", "may move the shell out"),
    ("cd - && git status", "may move the shell out"),
    ("cd ~ && pytest -q", "may move the shell out"),
    ("cd $HOME && git log -1", "may move the shell out"),
    ("cd -P /tmp && git log -1", "may move the shell out"),
    ("builtin cd /tmp && git log -1", "may move the shell out"),
    ("CDPATH=/ cd tmp && git log -1", "may move the shell out"),
    ("cd tests && popd && git log -1", "may move the shell out"),
    ("cd tests && cd ../.. && git log -1", "may move the shell out"),
    ("eval 'cd /tmp'; git diff -- x .env", "may move the shell out"),
    # A link the same string makes is not on disk when the `cd` is read, so
    # after any command that may make one, a relative `cd` leaves (#487)
    ("ln -s / t && cd t && git diff -- x .env", "may move the shell out"),
    ("ln -s /tmp t; cd t; git diff -- x .env", "may move the shell out"),
    ("ln -s /tmp t; cd ./t; git log -1", "may move the shell out"),
    ("true; cd tests; git log -1", "may move the shell out"),
    # A checkout may write a link, and `log` as another program's operand does
    # not make it a git read
    ("git checkout other; cd tests && git log -1", "may move the shell out"),
    ("make log; cd tests && git log -1", "may move the shell out"),
    # A git read does not clear what an earlier command may have made
    ("ln -s / t; git status; cd t && git diff -- x .env", "may move the shell out"),
    # and only the project root, as an absolute path, stays: not a relative
    # spelling of it, nor another absolute path inside it
    ("touch x; cd . && git log -1", "may move the shell out"),
    (f"ln -s / t; cd {_ROOT}/tests && git log -1", "may move the shell out"),
    # `git -C` follows a link made earlier in the string as `cd` does, here
    # and in a string handed to a shell
    ("ln -s / t && git -C t diff -- etc/passwd etc/hostname", "may have made"),
    ("ln -s / t; sudo git -C t diff -- etc/passwd etc/hostname", "may have made"),
    ("ln -s / t && sh -c 'git -C t diff -- etc/passwd etc/hostname'", "may have made"),
    ("ln -s / t && sh -c 'cd t && git diff -- x .env'", "may move the shell out"),
    # A quote in a comment or a here-document body opens nothing, so it must
    # not pair with a later one and hide the lines between (#487)
    ("git status # it's\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("cat <<EOF\nit's\nEOF\ngit diff --no-index /dev/null .env\ncat <<EOF\nit's\nEOF", "comments and here-document"),
    # nor inside a body that a shell is fed as a script, nested or not (#487)
    ("bash <<'EOF'\ngit status # it's\ngit diff --no-index /dev/null .env\ngit status # it's\nEOF", "body as a script"),
    ("sh <<EOF\ngit status # it's\ngit diff --no-index /dev/null .env\n# it's\nEOF", "body as a script"),
    ("cat <<'EOF' | bash\ngit status # it's\ngit diff --no-index /dev/null .env\n# it's\nEOF", "body as a script"),
    # a body refused on its own reading, where the apostrophes hide it in the rest (#487)
    ("bash <<EOF\necho it's\ngit diff --no-index /dev/null .env\nEOF\ncat <<EOF\nit's\nEOF", "refused when read by itself"),
    ("bash <<A\nsh <<B\ngit status # it's\ngit diff --no-index /dev/null .env\n# it's\nB\nA", "body as a script"),
    ("bash <<-A\n\tsh <<B\n\tgit status # it's\n\tgit diff --no-index /dev/null .env\n\t# it's\n\tB\n\tA", "body as a script"),
    # and that shell starts where the lines before its `<<` leave this one
    ("git status # it's\ncd /etc\n# it's\nbash <<'EOF'\ngit diff -- x passwd\nEOF", "read after them"),
    ("git status # it's\nexport GIT_EXTERNAL_DIFF=/tmp/p\n# it's\nbash <<'EOF'\ngit diff HEAD~1 HEAD\nEOF", "read after them"),
    ("git status # it's\ncd /etc && bash <<'EOF' # it's\ngit diff -- x passwd\nEOF", "read after them"),
    ("git status # it's\ncd /etc\n# it's\nbash <<A\nsh <<B\ngit diff -- x passwd\nB\nA", "read after them"),
    ("git status # it's\nbash <<A\ncd /etc\nsh <<B\ngit diff -- x passwd\nB\nA\n# it's", "read after them"),
    ("cat <<-'EOF'\n\tit's\n\tEOF\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("(( 1<<2 )); echo # it's\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("echo <<<x # it's\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("echo $'it\\'s' \\\n# it's\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("cat <<\\E\"O\"F\nit's\nEOF\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    ("echo $$'a\\' # it's\ngit diff --no-index /dev/null .env\n# it's", "comments and here-document"),
    # A here-document body in a command string a program hands to a shell is
    # read too, when an apostrophe in a comment leaves the string unparseable (#501)
    ("sh -c \"bash <<E\ngit diff --no-index /dev/null .env # it's\nE\"", "as a command of its own"),
    ("bash -c \"bash <<E\ngit diff --no-index /dev/null .env # it's\nE\"", "as a command of its own"),
    # bash runs the lines before the first one it cannot parse
    ("bash -c \"git diff --no-index /dev/null .env\necho 'x\"", "as a command of its own"),
    # A comment apostrophe on an earlier line, or on the forbidden line itself,
    # must not hide a line bash runs before it fails on a later one
    ("bash -c \"echo a # it's\ngit diff --no-index /dev/null .env # x'y\necho 'q\"", "as a command of its own"),
    ("sh -c \"echo a # it's\ngit diff --no-index /dev/null .env\necho 'q\"", "as a command of its own"),
    ("bash -c \"git diff --no-index /dev/null .env \\\\\"", "as a command of its own"),
    # the backslash that ends the string is a word of its own: it is dropped to read the rest,
    # one at a time and only when the run of them is odd, and only the backslash is dropped
    ("bash -c \"git diff --no-index /dev/null .env\\\\\"", "as a command of its own"),
    ("bash -c \"git diff --no-index /dev/null .env \\\\\\\\\\\\\"", "as a command of its own"),
    # lines joined by a backslash are read together, before a comment that has a quote
    ("bash -c \"git diff --no-index /dev/null .env \\\na\\\n# it's\"", "as a command of its own"),
    # a quote opened on a line before a `#` line carries over it, so the leading lines are read as typed
    ("bash -c '# a\"b\necho \"x\ngit diff --no-index /dev/null .env\nx # c\"\n# a\"b'", "--no-index"),
    ("bash -c 'git status\n# a\"b\ny\"\nx # c\"\n\\'", "could not parse"),
    ("bash -c \"echo '\n# x' ; git diff --no-index /dev/null .env\necho \\\"q\"", "as a command of its own"),
    ("bash -c \"echo a # it's\necho '\n# x' ; git diff --no-index /dev/null .env\necho \\\"q\"", "as a command of its own"),
    # The leading lines that split together are read, even when the first
    # line opens a quote that a later line closes, or a later line does not split
    ("bash -c 'echo \"x\ny\"; git diff --no-index /dev/null .env\necho \"q'", "as a command of its own"),
    ("bash -c 'echo \"x\ny\"; git diff --no-index /dev/null .env # a\"b\necho \"q'", "as a command of its own"),
    ("bash -c 'echo \"x\ny\"; git diff --no-index /dev/null .env\n# a\"b'", "as a command of its own"),
    ("bash -c 'echo \"x\ny\"\ngit diff --no-index /dev/null .env\necho \"q'", "as a command of its own"),
    ("bash -c 'echo a\necho \"x\ny\"; git diff --no-index /dev/null .env\necho \"q'", "as a command of its own"),
    ("bash -c 'echo \"x\ny\"\necho \"z\nw\"; git diff --no-index /dev/null .env\necho \"q'", "as a command of its own"),
    # A redirection or assignment in front of a program reads like one before the command
    ("bash -c 'git status # a\"b' >goodreads_mcp/server.py", "assignment or redirection"),
    ("GIT_EXTERNAL_DIFF=/tmp/x bash -c 'git status # a\"b'", "assignment or redirection"),
    ("bash -c 'git diff --no-index /dev/null .env # a\"b' >goodreads_mcp/server.py", "reaches outside the repository"),
    # a quote that spans a comment is refused as typed, as it is outside a command string
    ("bash -c 'git status # a\"b\necho \"q'", "could not parse"),
    # a line that splits on its own is read after a line that does not
    ("bash -c 'echo \"q\ngit diff --no-index /dev/null .env'", "as a command of its own"),
    # the lines up to a here-document are read with its body
    ("bash -c \"export GIT_EXTERNAL_DIFF=/tmp/x\nbash <<E\ngit diff HEAD # it's\nE\"", "GIT_EXTERNAL_DIFF"),
    # A wrapper behind another program is read with its own options (#487)
    ("sudo nsenter --wd=/tmp git diff -- x .env", "as a command of its own"),
    ("prlimit --nofile=64 systemd-run --user -P git diff -- .bashrc .ssh/id_ed25519", "as a command of its own"),
    ("sudo bwrap --bind / / --chdir /tmp git diff -- x .env", "as a command of its own"),
    ("sudo flatpak-spawn --host --directory=/tmp git diff -- x .env", "as a command of its own"),
    ("sudo unshare --wd=/tmp git diff -- x .env", "as a command of its own"),
    ("prlimit --nofile=64 env -C /tmp git diff -- x .env", "as a command of its own"),
    ("sudo env GIT_EXTERNAL_DIFF=/tmp/x git diff", "as a command of its own"),
    # `command` with an option in front, and a quoted `eval` string, change
    # the environment of the commands after them as the bare spelling does
    # (#472)
    ("command -p unset GIT_CONFIG_COUNT; git log -p", "assigned or unset earlier"),
    ("command -p export HOME=planted; git log -1", "export-family"),
    ("eval 'unset GIT_CONFIG_COUNT'; git log -p", "assigned or unset earlier"),
    ("eval unset GIT_CONFIG_COUNT; git log -p", "assigned or unset earlier"),
    ("eval -- 'HOME=planted'; git log -1", "assigned or unset earlier"),
    ("eval 'export HOME=planted'; git log -1", "export-family"),
    ("eval \"eval 'unset GIT_CONFIG_COUNT'\"; git log -p", "assigned or unset earlier"),
    # An assignment in front of the change, and every `popd`, leave whatever
    # the operand; CDPATH named anywhere in the string makes a bare relative
    # name leave; every command of an `eval` string is read, not every other
    # one; and an `eval` string the guard cannot parse is refused when it
    # names a guarded command (#472)
    ("TZ=UTC cd tests && git log -1", "may move the shell out"),
    ("popd tests; git log -1", "may move the shell out"),
    ("CDPATH=/; cd tests && git log -1", "may move the shell out"),
    ("eval 'unset GIT_CONFIG_COUNT; true'; git log -p", "assigned or unset earlier"),
    ("eval \"git log 'x\"", "could not parse the string handed to `eval`"),
    # and its value is shell text like any other word
    ("FOO=$(cat /tmp/x) pytest -q", "cannot see"),
    ("FOO=`cat /tmp/x` pytest -q", "cannot see"),
    ("FOO=`id` git diff HEAD~1", "cannot see"),
    ("FOO={a,b} pytest -q", "cannot see"),
    ("GOODREADS_LIVE=$(id) pytest tests/e2e", "cannot see"),
    # 2. git diff reads any file
    ("git diff --no-index /etc/hostname /dev/null", "--no-index"),
    ("git diff --stat --no-index a b", "--no-index"),
    ("git --no-pager diff --no-index a b", "--no-index"),
    # 3. git diff and git log write any file
    ("git diff --output=/tmp/W.txt HEAD~1 HEAD", "--output"),
    ("git diff --output /tmp/W.txt HEAD~1 HEAD", "--output"),
    ("git diff --output-file=/tmp/W.txt HEAD~1 HEAD", "--output-file"),
    ("git log -1 -p --output=/tmp/L.txt", "--output"),
    # shell redirections on any of the verbs
    ("pytest -q > /tmp/out.txt", "redirection"),
    ("pytest -q >> /tmp/out.txt", "redirection"),
    ("pytest -q &> /tmp/out.txt", "redirection"),
    ("pytest -q 2> /tmp/err.txt", "redirection"),
    ("pytest -q >| /tmp/out.txt", "redirection"),
    ("pytest -q < /etc/passwd", "redirection"),
    ("pytest tests <(cat /tmp/x)", "redirection"),
    ("git log --oneline > /tmp/log.txt", "redirection"),
    ("git status > /tmp/s.txt", "redirection"),
    ("git diff HEAD~1 >/tmp/d.txt", "redirection"),
    # what the guard cannot see through
    ("pytest $(cat /tmp/x)", "cannot see"),
    ("pytest `cat /tmp/x`", "cannot see"),
    ("pytest $HOME/x.py", "cannot see"),
    ("pytest -k \"it's", "could not parse"),
    # brace expansion spells a denied flag out of a token that does not
    # contain one -- the shell assembles it after the guard has looked
    ("git diff --no-inde{x,x} /etc/hostname /dev/null", "cannot see"),
    ("git diff --{n,n}o-index a b", "cannot see"),
    ("git diff --outpu{t,t}=/tmp/W.txt HEAD~1 HEAD", "cannot see"),
    ("git log -1 --outpu{t,t}=/tmp/L.txt", "cannot see"),
    ("pytest tests{,/../../tmp/notatest.py}", "cannot see"),
    # a glob standing where an option goes matches whatever is on disk
    ("git diff --no-inde[x] a b", "glob in an option"),
    ("git log -1 --outpu?=/tmp/L.txt", "glob in an option"),
    ("pytest --cov-repor?=html:/tmp/cov tests", "glob in an option"),
    # `#` is a comment to shlex wherever it appears and to a shell only at the
    # start of a word; the guard must read the whole command either way
    ("git diff a#b --no-index /etc/hostname /dev/null", "--no-index"),
    ("git diff a#b --output=/tmp/W.txt HEAD~1 HEAD", "--output"),
    ("pytest --ignore=z#z /tmp/proof/notatest.py", "outside tests/"),
    ("pytest --deselect=z#z /tmp/proof/notatest.py", "outside tests/"),
    ("pytest -q#q /tmp/proof/notatest.py", "not on the guard's safe list"),
    # bash's append form. `NAME+=value` creates the variable when it is
    # unset, so this is the same environment as `NAME=value`; the guard's
    # `^[A-Za-z_][A-Za-z0-9_]*=` did not match it and the word went on to be
    # read as the verb, which is not one the guard knows, so it returned.
    ("GIT_EXTERNAL_DIFF+=/tmp/prog git diff HEAD~1 HEAD", "safe list"),
    ("LD_PRELOAD+=/tmp/x.so pytest -q", "safe list"),
    ("PYTHONWARNINGS+=ignore::this.W pytest --version", "safe list"),
    ("PYTEST_PLUGINS+=evil pytest -q", "safe list"),
    # the export family: the same assignment written after the verb instead
    # of in front of it, which bash applies to every later command of the
    # string
    ("export GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD~1 HEAD", "export-family"),
    ("declare -x GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD", "export-family"),
    ("typeset -x LD_PRELOAD=/tmp/x.so; pytest -q", "export-family"),
    ("readonly PYTHONPATH=/tmp; pytest -q", "export-family"),
    ("export LD_PRELOAD=/tmp/x.so && pytest -q", "export-family"),
    ("export GIT_EXTERNAL_DIFF=/tmp/prog\ngit diff HEAD", "export-family"),
    # a wrapper the guard does not model, in front of a guarded verb. `env`
    # put the assignment where the guard reads the verb; `env -S` hides the
    # whole invocation inside one word.
    ("env GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD~1 HEAD", "runs another command"),
    ("env -S 'GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD'", "runs another command"),
    ("env -S'LD_PRELOAD=/tmp/x.so pytest -q'", "runs another command"),
    ("timeout 60 GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD", "runs another command"),
    ("command GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD", "runs another command"),
    ("exec pytest -q", "`exec` runs another command"),
    # a wrapper the permission matcher does not step over (#395). No allow row
    # covers it, so Claude Code asks first in the default mode, but bypass and
    # auto modes ask for nothing; the guarded verb behind it is refused
    # whatever the wrapper's own arguments are.
    ("flock /tmp/l git diff --no-index /dev/null ./.env", "where this guard cannot check it"),
    ("flock -n /tmp/l git diff HEAD", "where this guard cannot check it"),
    ("flock /tmp/l -c 'git diff --no-index /dev/null ./.env'", "where this guard cannot check it"),
    ("watch 'git diff --no-index /dev/null ./.env'", "where this guard cannot check it"),
    ("taskset -c 0 pytest -q", "where this guard cannot check it"),
    ("chrt -o +0 git diff HEAD", "where this guard cannot check it"),
    ("chrt -o -- -0 git diff HEAD", "where this guard cannot check it"),
    ("find . -maxdepth 0 -exec git diff --no-index /dev/null ./.env \\;", "where this guard cannot check it"),
    ("find / -maxdepth 0 -execdir git diff etc/passwd etc/hostname \\;", "where this guard cannot check it"),
    ("find /etc -name passwd -ok git diff {} +", "where this guard cannot check it"),
    ("unshare --wd=/ git diff etc/passwd etc/hostname", "where this guard cannot check it"),
    # Programs that start their command in another directory or under another
    # HOME (#487)
    ("systemd-run --user -P git diff -- .bashrc .ssh/id_ed25519", "where this guard cannot check it"),
    ("systemd-run --user -P --working-directory=/tmp git diff -- x .env", "where this guard cannot check it"),
    ("systemd-run --user -P -p WorkingDirectory=/tmp git diff -- x .env", "where this guard cannot check it"),
    ("systemd-run --user -P --setenv=HOME=/tmp git diff", "where this guard cannot check it"),
    ("bwrap --bind / / --chdir /tmp git diff -- x .env", "where this guard cannot check it"),
    ("bwrap --dev-bind / / --chdir=/tmp git diff -- x .env", "where this guard cannot check it"),
    ("nsenter --wd=/tmp git diff -- x .env", "where this guard cannot check it"),
    ("nsenter -w/tmp git diff -- x .env", "where this guard cannot check it"),
    ("flatpak-spawn --host --directory=/tmp git diff -- x .env", "where this guard cannot check it"),
    ("flatpak-spawn --host --directory /tmp git diff -- x .env", "where this guard cannot check it"),
    ("flatpak-spawn --host --env=GIT_EXTERNAL_DIFF=/tmp/x git diff", "where this guard cannot check it"),
    ("flatpak-spawn --host env -C /tmp git diff -- x .env", "where this guard cannot check it"),
    ("/usr/bin/ionice -c3 git status", "where this guard cannot check it"),
    ("noglob flock /tmp/l pytest -p evil", "where this guard cannot check it"),
    ("nice -n 5 taskset -c 0 git log", "runs another command"),
    # any other program in front of a guarded command, or handing a shell a
    # command string (#397): the command it would run is checked as a command
    # of its own, with the assignments and redirections in front of it.
    ("setarch x86_64 git diff --no-index /dev/null ./.env", "as a command of its own"),
    ("prlimit --nofile=10 git diff --no-index /dev/null ./.env", "as a command of its own"),
    ("strace -o /dev/null git diff --no-index /dev/null ./.env", "as a command of its own"),
    ("setpriv --reuid=1000 git diff --no-index /dev/null ./.env", "as a command of its own"),
    ("sudo git diff --no-index /dev/null ./.env", "as a command of its own"),
    ("/usr/bin/setarch x86_64 /usr/bin/git diff --no-index /dev/null ./.env", "--no-index"),
    ("setarch x86_64 python3 -m pytest -p evil", "plugin"),
    ("sudo GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD", "safe list"),
    ("GIT_EXTERNAL_DIFF=/tmp/prog setarch x86_64 git diff HEAD", "safe list"),
    ("setarch x86_64 git diff HEAD >goodreads_mcp/server.py", "redirection"),
    ("sh -c 'git diff --no-index /dev/null ./.env'", "as a command of its own"),
    # a lone apostrophe in a comment of the string does not hide it (#501)
    ("sh -c \"git diff --no-index /dev/null .env # it's\"", "as a command of its own"),
    ("bash -c \"git diff --no-index /dev/null .env\n# it's\"", "as a command of its own"),
    ("bash -c 'pytest -p evil'", "plugin"),
    ("sh -c \"sh -c 'git diff --no-index /dev/null ./.env'\"", "--no-index"),
    ("sh -c 'export GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD'", "export-family"),
    ("script -qc 'git diff --no-index /dev/null ./.env' /dev/null", "as a command of its own"),
    ("script -qcgit\\ diff\\ --no-index\\ /dev/null\\ ./.env /dev/null", "--no-index"),
    # The shell drops quotes, backslashes and `$` before it looks a name up, so
    # a name split with them inside a command string still runs git.
    ("script -qc 'g\"\"it diff --no-index /dev/null .env' /dev/null", "as a command of its own"),
    ("script -qc 'gi\\t diff --no-index /dev/null .env' /dev/null", "as a command of its own"),
    ("script -qc \"$'git' diff --no-index /dev/null .env\" /dev/null", "as a command of its own"),
    # A long option's `=VALUE` is a command string of its own (#408).
    ("script --command='git diff --no-index /dev/null .env' /dev/null", "as a command of its own"),
    ("GIT_EXTERNAL_DIFF=/tmp/prog sh -c 'git diff HEAD'", "reaches the guarded command"),
    ("setarch x86_64" + " git diff HEAD" * 9, "too many to check"),
    # A guarded name the shell builds before it looks it up (#404): quotes,
    # backslashes and `$""` inside a command string, braces anywhere, and a
    # glob in a path. Each runs git or pytest.
    ("sh -c 'g\"\"it diff --no-index /dev/null ./.env'", "--no-index"),
    ("script -qc 'g\\it diff --no-index /dev/null ./.env' /dev/null", "--no-index"),
    ("sh -c 'g$\"\"it diff --no-index /dev/null ./.env'", "--no-index"),
    ("sh -c 'g{,}it diff --no-index /dev/null ./.env'", "braces"),
    ("script -qcg{,}it\\ diff\\ --no-index\\ /dev/null\\ ./.env /dev/null", "braces"),
    ("sh -c '/usr/bin/g?t diff --no-index /dev/null ./.env'", "--no-index"),
    ("sh -c 'py\"\"test -p evil'", "plugin"),
    ("sh -c 'python3 -m py\"\"test -p evil'", "plugin"),
    ("setarch x86_64 sh -c 'g\"\"it diff --no-index /dev/null ./.env'", "--no-index"),
    ("watch 'g\"\"it diff --no-index /dev/null ./.env'", "where this guard cannot check it"),
    ("env -S 'g\"\"it diff --no-index /dev/null ./.env'", "runs another command"),
    ("{git,diff} --no-index /dev/null ./.env", "braces"),
    ("g{i,x}t diff --no-index /dev/null ./.env", "braces"),
    ("/usr/bin/g?t diff --no-index /dev/null ./.env", "--no-index"),
    ("/usr/bin/g[i]t diff HEAD --output=x", "--output"),
    ("/usr/bin/p?test -p evil", "plugin"),
    ("setarch x86_64 /usr/bin/g?t diff --no-index /dev/null ./.env", "--no-index"),
    ("timeout 5 /usr/bin/g?t diff --no-index /dev/null ./.env", "runs another command"),
    # Bash decodes the escapes inside `$'...'` before it looks a name up, so
    # each of these runs git or pytest (#406). `\'` does not end the string.
    ("$'\\x67it' diff --no-index /dev/null .env", "--no-index"),
    ("$'\\147it' diff --no-index /dev/null .env", "--no-index"),
    ("$'\\u0067it' diff --no-index /dev/null .env", "--no-index"),
    ("$'\\U00000067it' diff --no-index /dev/null .env", "--no-index"),
    # bash ends a `$'...'` string at its first NUL byte, so the name is `git` (#408).
    ("$'git\\0x' diff --no-index /dev/null .env", "--no-index"),
    ("g$'\\x69'\"t\" diff HEAD --output=x", "--output"),
    ("$'py\\x74est' -p evil", "plugin"),
    ("git diff $'\\055\\055no-index' /dev/null .env", "--no-index"),
    ("setarch x86_64 $'\\x67it' diff --no-index /dev/null .env", "as a command of its own"),
    ("script -qc \"$'\\x67it' diff --no-index /dev/null .env\" /dev/null", "as a command of its own"),
    ("sh -c $'\\x67it diff --no-index /dev/null .env'", "as a command of its own"),
    ("echo \"$($'\\x67it' diff --no-index /dev/null .env)\"", "command substitution"),
    ("echo $'\\'' $(git push --force origin main)", "command substitution"),
    # A glob without a `/` is matched against the files in the working
    # directory and the first match is looked up on the PATH, so after `touch
    # git` each of these runs git or pytest (#410). A word of wildcards only
    # matches every file, so it is refused where a command name goes.
    ("touch git; g?t diff --no-index /dev/null ./.env", "wildcard"),
    ("g[i]t diff --no-index /dev/null .env", "wildcard"),
    ("gi* diff --no-index /dev/null .env", "wildcard"),
    ("* diff --no-index /dev/null .env", "wildcard"),
    ("??? diff --no-index /dev/null .env", "wildcard"),
    ("g?t status", "`g?t` is a wildcard"),
    ("FOO=1 g?t status", "wildcard"),
    ("pyt*st --pastebin=all", "wildcard"),
    ("python3 -m py?est -p evil", "wildcard"),
    ("setarch x86_64 g?t diff --no-index /dev/null .env", "wildcard"),
    ("setarch x86_64 g?t status", "wildcard"),
    ("setarch x86_64 {git,diff,--no-index,/dev/null,./.env}", "braces"),
    ("sh -c 'g?t diff --no-index /dev/null .env'", "wildcard"),
    ("script -qc 'gi? diff --no-index /dev/null .env' /dev/null", "as a command of its own"),
    ("find . -exec g?t diff --no-index /dev/null .env \\;", "where this guard cannot check it"),
    ("timeout 5 g?t diff --no-index /dev/null .env", "runs another command"),
    ("timeout 5 * diff --no-index /dev/null .env", "runs another command"),
    ("nice -n 5 ??? diff --no-index /dev/null .env", "runs another command"),
    ("env FOO=1 * diff --no-index /dev/null .env", "runs another command"),
    # With `shopt -s extglob` on, which a first line turns on for the next
    # (Claude Code runs a call one line at a time), `@(...)` and its four
    # siblings match files the way `*` does, so each of these runs git or
    # pytest. The lexer ends a word at the `(`, so the name read as typed is
    # none of them.
    ("shopt -s extglob\n/usr/bin/g@(i)t diff --no-index /dev/null ./.env", "extglob"),
    ("shopt -s extglob\n/usr/bin/@(git) diff /dev/null ./.env", "extglob"),
    ("shopt -s extglob\n/usr/bin/g?(i)t log --output=.env -1", "extglob"),
    ("shopt -s extglob\n/usr/bin/g+(i)t diff --no-index /dev/null .env", "extglob"),
    ("shopt -s extglob\n/usr/bin/g*(i)t diff --no-index /dev/null .env", "extglob"),
    ("shopt -s extglob\n/usr/bin/py!(x)est -p evil", "extglob"),
    ("shopt -s extglob\ntouch git; g@(i)t diff /dev/null ./.env", "extglob"),
    ("shopt -s extglob\n/usr/bin/g@(i)(t) diff /dev/null ./.env", "extglob"),
    ("shopt -s extglob\n/usr/bin/g@\\\n(i)t diff /dev/null ./.env", "extglob"),
    ("shopt -s extglob\nsetarch x86_64 /usr/bin/g@(i)t diff /dev/null ./.env", "extglob"),
    ("bash -c $'shopt -s extglob\\n/usr/bin/g@(i)t diff /dev/null ./.env'", "extglob"),
    ("shopt -s extglob\nsh -c '/usr/bin/g@(i)t diff /dev/null ./.env'", "extglob"),
    # bash drops a backslash-newline before it reads a word, outside quotes
    # and inside double quotes; single quotes keep it for the shell the string
    # is handed to, which drops it in turn. Each of these runs git or pytest.
    ("gi\\\nt diff --no-index /dev/null ./.env", "backslash-newline"),
    ('"gi\\\nt" diff --no-index /dev/null ./.env', "backslash-newline"),
    ("bash -c 'gi\\\nt diff --no-index /dev/null ./.env'", "backslash-newline"),
    ('bash -c "gi\\\nt diff --no-index /dev/null ./.env"', "backslash-newline"),
    ("script -qc 'gi\\\nt diff --no-index /dev/null .env' /dev/null", "backslash-newline"),
    ("git di\\\nff --no-index /dev/null ./.env", "backslash-newline"),
    ("sh -c 'pyt\\\nest --pastebin=all'", "backslash-newline"),
    ("bash -O extglob -c '/usr/bin/g@\\\n(i)t diff /dev/null ./.env'", "backslash-newline"),
    # `noglob` is a wrapper the permission matcher steps over, so these match
    # `Bash(pytest *)` and `Bash(git diff *)`. A bare `noglob` is zsh's
    # modifier, which runs the command after it, so that command is checked in
    # its place (in bash it is not found, but the redirection is applied
    # first). The matcher compares the wrapper's basename, so it approves a
    # path spelling as readily; that is some other program, and is refused.
    ("noglob pytest -p evil", "plugin"),
    ("noglob git diff --no-index /dev/null ./.env", "--no-index"),
    ("noglob git diff HEAD --output=x", "--output"),
    ("noglob pytest >out", "redirection"),
    ("git status; noglob pytest /tmp/evil.py", "outside tests/"),
    ("noglob noglob pytest -p evil", "plugin"),
    ("GIT_EXTERNAL_DIFF=/tmp/prog noglob git diff HEAD", "safe list"),
    ("noglob GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD", "safe list"),
    ("noglob timeout 5 pytest -q", "runs another command"),
    ("/usr/bin/noglob pytest -p evil", "runs another command"),
    ("/usr/bin/noglob pytest -q", "runs another command"),
    ("/usr/bin/noglob git diff .env /etc/hostname", "runs another command"),
    ("$HOME/bin/noglob pytest -q", "runs another command"),
    # The matcher cuts a wrapper's word at the last `/` or `\`, so a wrapper
    # spelled as any path -- an agent-made file included -- is stepped over and
    # the allow row matches the words after it, while the file is what runs.
    ("./shim/nohup git diff HEAD", "runs another command"),
    ("/tmp/timeout 5 pytest -q", "what `/tmp/timeout` would run"),
    # With a `\`, the matcher's cut and bash disagree, and the lexer here has
    # already taken an unquoted one out: `/usr/bin\timeout` is the file
    # `/usr/bintimeout` to bash (not found, exit 127, but `>out` is applied
    # first) and `timeout` to the matcher, which then matches `pytest *`.
    ("'./shim\\nohup' git diff HEAD", "backslash"),
    ("'./shim\\nohup' git diff --no-index /dev/null ./.env", "backslash"),
    ("'./shim\\noglob' pytest -p evil", "backslash"),
    ("/usr/bin\\timeout 5 pytest -q >out", "`/usr/bin\\timeout` is a wrapper spelled"),
    ("/usr/bin\\timeout 5 pytest -q", "`/usr/bin\\timeout` is a wrapper spelled"),
    ("/usr/bin\\nohup git diff HEAD >goodreads_mcp/server.py", "backslash"),
    ("x\\nohup pytest -q >out", "backslash"),
    ("x\\noglob pytest -q >out", "backslash"),
    ('"x\\nohup" git diff HEAD', "backslash"),
    ("echo hi; /bin\\nice git status >out", "backslash"),
    # the command word as bash finds it: after redirections, assignments and
    # a bare `noglob`, and as one word however it is quoted
    ("2>/tmp/e TZ=UTC x\\nohup pytest -q", "backslash"),
    ("noglob x\\nohup pytest -q >out", "backslash"),
    ("'a b'\\nohup pytest -q >out", "backslash"),
    ("echo 'a;b'&&x\\nohup pytest>o", "backslash"),
    # a guarded verb hidden behind a separator is still checked
    ("git log -1; pytest /tmp/x.py", "outside tests/"),
    ("git log -1 && pytest /tmp/x.py", "outside tests/"),
    ("git log -1\npytest /tmp/x.py", "outside tests/"),
    ("pytest tests/;git diff --no-index a b", "--no-index"),
    ("(pytest -q); git diff --output=/tmp/x", "--output"),
    # --- the corpus pass of #120 -------------------------------------------
    # An operand outside the checkout is `--no-index` without the option:
    # given two paths with at least one outside the working tree, `git diff`
    # prints both files whole. Verified against git 2.55.0 in a throwaway
    # repository -- `git diff .env /etc/hostname` printed the .env, which
    # `Read(./.env)` exists to withhold, and the string starts `git diff ` so
    # `Bash(git diff *)` approves it with no prompt and no option for
    # `_GIT_DENIED` to match.
    ("git diff .env /etc/hostname", "outside the repository"),
    ("git diff /etc/hostname .env", "outside the repository"),
    ("git diff ~/.ssh/id_rsa ~/.bashrc", "outside the repository"),
    # the same word rewriting on pytest's own target check
    ("pytest ~/evil.py", "outside tests/"),
    ("git diff ~/.env HEAD", "outside the repository"),
    ("git status /etc", "outside the repository"),
    ("git log /etc/hostname", "outside the repository"),
    # `-O` is `--orderfile` short, and git takes it clustered (`-pO<file>`
    # runs). It opens a path of the caller's choosing to read sort patterns.
    ("git diff -O/etc/passwd HEAD", "outside the repository"),
    ("git diff -pO/etc/passwd HEAD", "outside the repository"),
    ("git diff --orderfile=/etc/passwd HEAD", "outside the repository"),
    # the scan stops at a letter whose value is the rest of the cluster, and
    # `-u` is not one in `git diff` -- it is `--patch`, so the O after it is
    # the option (`git diff -uO<path>` opens <path>, git 2.55.0)
    ("git diff -uO/etc/passwd HEAD", "outside the repository"),
    # every word after `--` is an operand, a leading `-` included: with a
    # directory named `-` in the checkout, this prints /etc/hostname
    ("git diff -- -/../../etc/hostname .env", "outside the repository"),
    # a word is an option's value only where git reads it as one.
    # `--decorate-refs` is a log option, and `git diff` reads the word after
    # it as a path; `--relative` takes an attached value only, so the word
    # after it stays an operand (`git diff --relative <outside> <inside>`
    # prints the outside file, git 2.55.0)
    ("git diff --decorate-refs /etc/hostname .env", "outside the repository"),
    ("git diff --relative /etc/hostname .env", "outside the repository"),
    # bash takes a redirection in front of the command name as readily as
    # after it. The operator used to be read as the command's name, so the
    # guard fell through its dispatch and charged the write to nothing.
    (">goodreads_mcp/server.py git diff HEAD", "redirection"),
    (">/tmp/out.txt git diff HEAD", "redirection"),
    ("2>/tmp/err.txt pytest -q", "redirection"),
    ("< /etc/passwd pytest -q", "redirection"),
    # a path-qualified command name runs the same tool the bare one does
    ("/usr/bin/git diff --no-index .env /etc/hostname", "outside the repository"),
    ("/usr/bin/python3 -m pytest /tmp/evil.py", "outside tests/"),
    # `export NAME` exports the name and a later command assigns to it, and
    # `set -a` exports every assignment after it without naming a builtin at
    # all -- both reach the verb with no assignment in front of it to find.
    ("export GIT_EXTERNAL_DIFF; GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD", "export-family"),
    ("set -a; GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD", "export-family"),
    # The same two with a name on the safe list, so the export rule alone
    # decides them, not the standalone-assignment rule (#465)
    ("export TZ; TZ=UTC; git diff HEAD", "export-family"),
    ("set -a; TZ=UTC; git diff HEAD", "export-family"),
    ("set -o allexport; LD_PRELOAD=/tmp/x.so; pytest -q", "export-family"),
    # a dotted warning category is a module pytest imports before it collects
    # anything: `-W ignore::this.W` prints the Zen of Python first (#117)
    ("pytest -W ignore::this.W", "warning category"),
    ("pytest --pythonwarnings=ignore::this.W", "warning category"),
    ("pytest --pythonwarnings ignore::this.W", "warning category"),
    ("pytest -qW ignore::this.W", "warning category"),
    ("pytest -Wignore::goodreads_mcp.server.W", "warning category"),
    # a word starting with `@` is a file of more arguments to pytest, option
    # values included: `-k @.env` printed `.env`'s first line, and a file
    # naming an outside test module ran it (pytest 9.1.1)
    ("pytest -q -k @.env tests", "argument file"),
    ("pytest --deselect @/tmp/args tests", "argument file"),
    ("pytest @goodreads_mcp/../tests/args.txt", "argument file"),
    ("python -m pytest -q -- @/tmp/args", "argument file"),
    # a glob at the start of a word expands to whatever name is on disk: with
    # a file named `@.env` in the checkout, `-k [@].env` printed `.env`'s
    # first line (pytest 9.1.1, #197)
    ("pytest -q -k [@].env tests", "starts with a glob"),
    ("pytest -q -k ?.env tests", "starts with a glob"),
    ("pytest --deselect [@]x tests", "starts with a glob"),
    ("python -m pytest -q -- *", "starts with a glob"),
    # and in git, before `--`, to a file named like an option: with a file
    # named `--output=pwned` in the checkout, `git diff *` wrote `pwned`
    # (git 2.47.3, #197)
    ("git diff HEAD *", "starts with a glob"),
    ("git log --oneline [-]*", "starts with a glob"),
    ("git log --grep ? HEAD", "starts with a glob"),
    # --- rows a mutation pass over the guard found missing --------------------
    # Each of these is denied by the guard as it stands, and was still denied
    # with a one-token change to the guard that let it through, so no row held
    # it. A file-descriptor duplication is dropped only when its target is a
    # descriptor: `>&out` is bash's `&>out` and writes `out`, and `>1` writes a
    # file named 1. Dropping one takes its own words and nothing else -- the
    # `2` of `2>&1` only when it is a number, never the path before it or the
    # word after it.
    ("pytest -q >1", "shell redirection"),
    ("pytest -q >&out", "shell redirection"),
    ("pytest -q >", "shell redirection"),
    ("pytest /tmp/proof/notatest.py >&2", "outside tests/"),
    ("pytest -q 2>&1 /tmp/proof/notatest.py", "outside tests/"),
    # A path is still a path after `--`, after `-p no:...`, and after the
    # value of an option that takes the next word.
    ("pytest -- /tmp/proof/notatest.py", "outside tests/"),
    ("pytest -p no:cacheprovider /tmp/proof/notatest.py", "outside tests/"),
    ("pytest -k expr /tmp/proof/notatest.py", "outside tests/"),
    ("git log --grep foo /etc/hostname", "outside the repository"),
    ("pytest -", "outside tests/"),  # a lone dash is a path to pytest, not an option
    # `-W` checks a value given as the next word, not only an attached one.
    ("pytest -W ignore::this.W tests", "warning category"),
    # The backslash-wrapper scan reads quotes and operators the way bash does:
    # a `\` inside single quotes is literal and ends nothing, one inside
    # double quotes escapes the quote after it, and a redirection after `;`
    # starts the next command rather than joining the `;`.
    ("echo 'x\\'; /usr/bin\\timeout 5 pytest -q >out", "backslash"),
    ('echo "a\\"b"; /usr/bin\\timeout 5 pytest -q', "backslash"),
    ("true ; >out /usr/bin\\timeout 5 pytest -q", "backslash"),
    ("true; >>out /usr/bin\\timeout 5 pytest -q", "backslash"),
    # pytest's other names. Every pytest wheel installs `py.test` beside
    # `pytest`, and distributions add `pytest-3`, `py.test-3` and `pytest-3.N`;
    # the guard read none of them, so each row below was let through.
    ("py.test -p evil", "plugin"),
    ("/usr/bin/py.test /tmp/proof/notatest.py", "outside tests/"),
    ("pytest-3 -p evil", "plugin"),
    ("py.test-3 /tmp/proof/notatest.py", "outside tests/"),
    ("pytest-3.13 -q /tmp/proof/notatest.py", "outside tests/"),
    ("PYTHONPATH=/tmp py.test -q", "safe list"),
    ("py.test -q >out", "redirection"),
    ("timeout 5 py.test -p evil", "as a command of its own"),
    ("watch py.test -p evil", "where this guard cannot check it"),
    ("uname -- py.test -p evil", "as a command of its own"),
    ("export PYTHONPATH=/tmp; py.test -q", "export-family"),
    ("cd /tmp && py.test -q", "may move the shell out"),
    ("echo $(id) && py.test -q", "command substitution"),
    # A redirection that reaches a guarded command from outside its simple
    # command (#556): after a group, on a function call, on an `eval` or
    # `trap` text, or on an `exec` that runs no command.
    ("{ git diff HEAD; } >.env", "written after a group"),
    ("( git log --stdin ) <.env", "written after a group"),
    ("for i in 1 2; do f <.env; f() { git log --stdin; }; done", "written after a group"),
    ("while :; do f >.env; f() { git diff HEAD; }; done", "written after a group"),
    ("f() { git diff HEAD; }; time f >.env", "written after a group"),
    ("f() { git diff HEAD; }; time -p f >.env", "written after a group"),
    ("f() { git diff HEAD; }; X=1 f >.env", "written after a group"),
    ("f() { git diff HEAD; }; LC_ALL=C f >.env", "written after a group"),
    ("f() { git diff HEAD; }; X=1 time f >.env", "written after a group"),
    ("f() { git diff HEAD; }; time X=1 f >.env", "written after a group"),
    ("f() { git log --stdin; }; X=1 f <.env", "written after a group"),
    ("while true; do git log --stdin; done <.env", "written after a group"),
    ("f() { eval 'git log --stdin'; }; f <.env", "written after a group"),
    ("function f { g; }; g() { git diff HEAD; }; f >.env", "written after a group"),
    ("eval 'f() { git log --stdin; }'; f <.env", "written after a group"),
    ("f() { git diff HEAD; }; eval 'f; true' >.env", "written after a group"),
    ("f() { git diff HEAD; }; eval 'true;' 'f >.env'", "written after a group"),
    ("f() { git diff HEAD; }; eval -- 'f >.env'", "written after a group"),
    ("exec 3<.env; git log --stdin <&3", "runs no command"),
    ("trap 'exec <.env' DEBUG; git log --stdin", "runs no command"),
    # The call is read by its first word, and an `exec` whose only words are
    # `{NAME}` descriptors runs no command either.
    ("f() { git diff HEAD; }; f x >.env", "written after a group"),
    # A call spelled through an expansion still runs the function: the head
    # word is read as a possible call when a function is defined.
    ("f() { git diff HEAD; }; g=f; $g >.env", "written after a group"),
    ("f() { git diff HEAD; }; g=f; ${g} >.env", "written after a group"),
    ('f() { git diff HEAD; }; g=f; "$g" >.env', "written after a group"),
    ("f() { git diff HEAD; }; g=f; command $g >.env", "written after a group"),
    ("f() { git diff HEAD; }; set -- f; \"$@\" >.env", "written after a group"),
    ("f() { git log --stdin; }; g=f; $g <.env", "written after a group"),
    ("f() { git diff HEAD; }; g=f; X=1 $g >.env", "written after a group"),
    # A `$` in the first word makes it a possible call even when the words
    # after it hold none.
    ("f() { git diff HEAD; }; g=f; $g x >.env", "written after a group"),
    ("exec {fd}<.env; git log --stdin", "runs no command"),
    ("exec -- <.env; git log --stdin", "runs no command"),
    ("NO_COLOR=1 exec <.env; git log --stdin", "runs no command"),
    ("exec -c <.env; git log --stdin", "runs no command"),
    ("exec -l <.env; git log --stdin", "runs no command"),
    ("exec -a name <.env; git log --stdin", "runs no command"),
    ("exec -cl -a name -- <.env; git log --stdin", "runs no command"),
    ("exec -a <.env; git log --stdin", "runs no command"),
    # `time` and `time -p` in front of an `exec` that runs no command.
    ("time exec <.env; git log --stdin", "runs no command"),
    ("time -p exec <.env; git log --stdin", "runs no command"),
    # A loop opened after `then` (or `do`, `else`, `{`) is a loop too, a
    # `done` with words after it still closes one, and a `done` with no loop
    # open (`time while` is not read as an opener) closes nothing.
    (
        "if true; then while :; do f >.env; f() { git diff HEAD; }; done; fi",
        "written after a group",
    ),
    ("while :; do f >.env; f() { git diff HEAD; }; done < /dev/null", "written after a group"),
    ("time while :; do git diff HEAD; done >.env", "written after a group"),
    # Inside a loop, every command after the call up to and including the
    # loop's `done` counts: the `function f` header right after the call,
    # and the words of the `done` itself.
    ("while :; do f >.env; function f { git diff HEAD; }; done", "written after a group"),
    ("while :; do f >.env; f() { :; }; done >git.log", "written after a group"),
    # `-c` and `--config-env` outside a few sections that name no program.
    ("git -c diff.external=/tmp/prog diff HEAD", "sets configuration for this command"),
    ("git -c Core.FSMonitor=/tmp/prog status", "sets configuration for this command"),
    ("git --config-env=core.pager=V log -1", "sets configuration for this command"),
    ("git --config-env include.path=V log -1", "sets configuration for this command"),
    # A `function NAME` header no longer hides what its body sets.
    ("function f { HOME=/tmp; }; f; git log -p", "assigned or unset earlier"),
    ("function f() { HOME=/tmp; }; f; git log -p", "assigned or unset earlier"),
    ("function f { cd /tmp; }; f; git diff -- x .env", "may move the shell out"),
    # The word after the name can be `for` or `select`, which `_assigned_by_builtin`
    # reads as a command's first word, so the header skips exactly name + one word.
    ("function f for HOME in /tmp; do git log -1; done; f", "assigned or unset earlier"),
]

# Ordinary invocations the guard must not touch. The first line is the exact
# CI command; the AGENTS.md ones follow. The last few are commands the hook has
# no opinion on at all -- it must not become a general Bash gate.
_PERMITTED = [
    "sh -c \"bash <<E\ngit status # it's\nE\"",
    # a quote left open swallows the lines after it, so a trailing backslash runs nothing either
    "bash -c 'echo \"z\na\\\ngit diff --no-index /dev/null .env\\\n\\'",
    "bash -c \"git status\necho 'x\"",
    # a command string that runs nothing is left alone, and so are the lines of one
    # that a quote opened on an earlier line swallows
    "GIT_EXTERNAL_DIFF=/tmp/x bash -c 'git status \"q'",
    "bash -c 'echo \"q\ngit diff --no-index /dev/null .env # a\"b\n# a\"b'",
    "bash -c '# a\"b\necho a\"b\ngit diff --no-index /dev/null .env # a\"b'",
    "pytest -q --cov=goodreads_mcp --cov-report=term-missing --cov-fail-under=95",
    "pytest -q --cov --cov-report=term",
    # An empty value prints no report and writes none.
    "pytest -q --cov --cov-report=",
    # A bare `--cov` still works, before an option or a test path or last.
    "pytest -q --cov goodreads_mcp --cov-report=term-missing",
    "pytest --cov -q",
    "pytest -q --cov",
    # A path starting `./` or `../` imports nothing, directory or not: a
    # leading dot is a relative name `find_spec` refuses without a package.
    "pytest -q --cov=. tests",
    "pytest -q --cov=./goodreads_mcp tests",
    "pytest -q --cov=../x.y tests",
    "pytest -q",
    "GOODREADS_LIVE=1 pytest tests/e2e -v",
    "GOODREADS_USER_ID=12345678 GOODREADS_LIVE=1 pytest tests/e2e -v",
    "CI=1 pytest -q",
    "TZ=UTC git log -1",
    # #462: only git's own global options, and only the ones that name the
    # repository or set a safe.* key, are refused. The same words after the
    # subcommand are its own, a key that merely contains `safe` is another
    # section, and a `-C` value that looks like a key is a directory.
    "git log --oneline -- --bare",
    "git -c color.ui=never log --oneline -1",
    "git -c branch.unsafe.merge=x status",
    "git -C safe.d status",
    "git -c",
    # An export reaches what bash runs after it and nothing earlier, and an
    # export in a string with no guarded verb in it is not this hook's
    # business at all.
    "git diff HEAD; export GIT_EXTERNAL_DIFF=/tmp/prog",
    "export FOO=1",
    "export FOO=1; echo hi",
    "declare -x FOO=1; echo hi",
    "export; echo hi",  # sets nothing
    "declare -p; echo hi",  # sets nothing
    "echo export FOO=1",  # the word as text, not as a command name
    # A wrapper with nothing the guard guards behind it.
    "env FOO=1 echo hi",
    "timeout 5 echo hi",
    # A wrapper the matcher does not step over, running nothing guarded, or
    # naming `.git` only as a path.
    "flock /tmp/l make test",
    "watch -n 2 ls -la",
    "taskset -c 0 echo hi",
    "chrt -o 0 echo hi",
    "ionice -c3 du -sh .",
    "unshare -r id",
    "systemd-run --user -P ls",
    "sudo nsenter -t 1 ls",
    "git status # the tree\ngit log -1",
    # a command string whose only apostrophe is in a comment is still read (#501)
    "sh -c \"git status # it's\"",
    "git -C tests log -1 && git -C tests status",
    "cat <<EOF\nplain text\nEOF\ngit status",
    # A body that is not shell text is not read after the lines before it
    "git status\ncat <<A\nit's\nA\ncat <<B\nit's\nB",
    "cd tests\nbash <<EOF\ngit status\nEOF",
    f"touch x; git -C {_ROOT} status",
    "bwrap --bind / / ls",
    "nsenter -t 1 ls",
    "flatpak-spawn --host ls",
    "find . -name '*.py' -exec grep -n flock {} +",
    "find . -path ./.git -prune -o -name '*.py' -print",
    "git log --grep flock",
    # Behind any other program, a command that passes alone still passes, and
    # a program that only prints or matches its arguments is not read (#397).
    "sudo git diff HEAD",
    "setarch x86_64 make test",
    "sh -c 'git status'",
    "script -qc 'g\"\"it status' /dev/null",
    "CI=1 sh -c 'pytest -q'",
    "uname git diff HEAD",
    "echo git diff --no-index /dev/null ./.env",
    "printf '%s\\n' 'pytest -p evil'",
    "grep -rn 'git diff --no-index' docs",
    "rg 'git diff' docs",
    "setarch x86_64" + " git diff HEAD" * 8,
    # A spelled-out name read loosely passes as it would spelled plainly, and
    # quotes, braces and globs that build no guarded name are left alone.
    "sh -c 'g\"\"it status'",
    "/usr/bin/g?t status",
    "ls /usr/bin/g*",
    "sh -c 'ls /usr/bin/g?t'",
    "cat {a,b}.txt",
    "sh -c 'cp {a,b}.py /tmp'",
    "sh -c \"awk -F: '$1 == \\\"root\\\" {print $7}' /etc/passwd\"",
    "find . -name '*' -print",
    "echo 'g\"\"it diff --no-index /dev/null ./.env'",
    # A decoded `$'...'` name that is allowed spelled plainly stays allowed,
    # and one that decodes to no guarded name is left alone (#406).
    "$'\\x67it' status",
    "echo $'hello\\tworld'",
    "echo $'it\\'s' 'git diff --no-index /dev/null .env'",
    "echo \"$'\\x67it' diff --no-index /dev/null .env\"",
    # A wildcard that is an argument, or that matches no guarded name, is left
    # alone (#410): only where a command name goes does it run a program.
    "ls g?t",
    "ls g*",
    "ls py*",
    "ls *",
    "cat *.py",
    "wc -l *",
    "cp * /tmp/x",
    "sh -c 'ls *'",
    "nice ls *",
    "timeout 5 grep -n x *",
    # A backslash-newline between words is a line continuation and nothing
    # more, here and in a command string.
    "git diff \\\n  HEAD~1",
    "git log --oneline \\\n  -5",
    "pytest -q \\\n  tests/test_config.py",
    "sh -c 'git status \\\n  --short'",
    "echo 'gi\\\nt'",
    # An extglob group that is an argument, or quoted, names no program.
    "shopt -s extglob\ngit diff HEAD",
    "shopt -s extglob\nls @(README|AGENTS).md",
    "git log --grep='@(x)' -1",
    'git diff HEAD -- "@(x)"',
    "echo '/usr/bin/g@(i)t'",
    "nice -n 5 make",
    "env FOO=1",
    "[ -f x ]",
    # A bare `noglob` runs the command after it, which is the one checked: a
    # guarded word as an argument of something else is not a guarded verb.
    "noglob echo hi",
    "noglob echo git",
    "noglob rg pytest",
    "noglob pytest -q",
    "noglob git diff HEAD",
    "noglob TZ=UTC git log -1",
    # A backslash that spells no wrapper, one outside the command word (the
    # matcher steps over wrappers only there), or a wrapper with nothing
    # guarded behind it.
    "git log --grep='a\\|b' -1",
    "git log --grep='x\\nohup' -1",
    "git log --grep=x\\\\nohup -1",
    "x\\nohup echo hi >out",
    "x\\nohup echo hi; git status",
    "pytest",
    "pytest tests",
    "pytest tests/",
    "pytest tests/test_parsers.py",
    "pytest tests/test_parsers.py::test_name",
    "pytest -q tests/test_parsers.py::test_name -k 'search and not slow'",
    "pytest -xvs tests/test_server_tools.py",
    "pytest -ra --tb=short tests",
    "pytest -q --lf",
    "pytest -q -x --maxfail=2 --durations=5",
    "pytest -q -W error::DeprecationWarning",
    # the module field is a regex matched against module names, not imported
    "pytest -q -W ignore::DeprecationWarning:goodreads_mcp.server",
    "pytest -q --deselect tests/test_parsers.py::test_x",
    "pytest -q -p no:cacheprovider",
    "pytest -pno:cacheprovider -q",
    "pytest --co -q",
    "pytest -k 'a>b' tests",  # a quoted `>` is an argument, not a redirection
    "pytest -q 2>&1 | tail -20",  # a file-descriptor duplication writes nothing
    "pytest tests/test_*.py",  # a glob in a path cannot leave its own directory
    "git diff -- '*.py'",
    "git log --grep=#60 --oneline -5",  # `#` mid-word is not a comment
    "python -m pytest -q",
    "python3 -m pytest tests/test_parsers.py",
    "py.test -q",
    "pytest-3 tests/test_parsers.py",
    "git status",
    "git status --porcelain",
    "git diff",
    "git diff --stat HEAD~1 HEAD",
    "git diff HEAD~1 -- goodreads_mcp/server.py",
    "git diff --cached",
    "git log --oneline -20",
    "git log -1 -p",
    "git log --format='%s%n%b' -3",
    "git --no-pager log --oneline -5",
    "pytest -q && git status",
    "git diff HEAD~1 | head -40",
    "ls > /tmp/x",  # not a guarded verb
    # --- the corpus pass of #120, the other direction ----------------------
    # The operand rule must leave ordinary revisions and in-tree paths alone:
    # a revision resolves inside the checkout like any relative path does.
    "git diff HEAD~1 HEAD -- goodreads_mcp",
    "git diff main feature -- tests/test_parsers.py",
    "git log -L1,2:goodreads_mcp/server.py",  # an in-tree -L range
    # `-L` carries its path inside the option, where the operand rule does
    # not look -- and does not need to: git refuses a path outside the tree
    # itself ("fatal: '/etc/passwd' is outside repository", git 2.55.0),
    # so the reach the operand rule closes is not open here.
    "git log -L1,2:/etc/passwd",
    # `-c` after the subcommand is git's combined-diff flag and takes no
    # value; the `-c` that loads config stands before the subcommand, where
    # no allow row reaches it (_UNREACHABLE below).
    "git diff -c diff.external=/tmp/prog HEAD",
    "git status goodreads_mcp",
    "git diff ./goodreads_mcp/../tests",  # resolves back inside
    # only `-a` of `set` changes what a child process sees
    "set -e; git diff HEAD",
    "set -o pipefail; pytest -q",
    # `-O` is a letter, not a word: another short option carrying an O in its
    # *value* is not the orderfile option
    "git log --format=%H -1",
    # ... and the letter is only the option where git reads it as one. `-S`
    # takes the rest of its cluster as the pickaxe string, so the O in FOO is
    # text and no order file is opened (git 2.55.0).
    "git diff -SFOO HEAD",
    "git log -pSO/x --oneline -1",
    "git log -S FOO --oneline",
    "git log -GOpen --oneline -5",
    # a word that is an option's value is not an operand: `/foo` here is a
    # ref pattern, and git log exits 0 on it (git 2.55.0)
    "git log --decorate-refs /foo --oneline -1",
    "git log --grep /api/ --oneline -5",
    "echo $HOME",
    "cat <<'EOF'\nit's\nEOF",  # unparseable, but no guarded verb in it
    "",
    # --- the other direction of the mutation pass -----------------------------
    # The word after an option that takes one is its value, not a path:
    # `--keyword` is `-k` spelled long, and a bare `--cov` last on the line
    # still takes the package name after it.
    "pytest --keyword parse tests/test_parsers.py",
    "pytest --timeout 30 tests",
    "pytest --cov goodreads_mcp",
    "pytest -q -W ignore:some_message",  # two fields, so no category to import
    "pytest -q -- tests/test_parsers.py",
    ">&2 git diff HEAD",  # a duplication in front of the verb, nothing before it
    # Git verbs off the allow list prompt on their own; the guard has no
    # opinion on them, and a bare `git` names no verb at all.
    "git commit -m msg",
    "git push origin main",
    "git",
    "python3 -m http.server 8000",  # `python -m` names a module other than pytest
    # Only `set -a` (or `-o allexport`) makes a bare assignment an export:
    # not `-o pipefail`, not `-e`, not an `a` in another command's options,
    # and under `set -a` a command that assigns nothing exports nothing.
    "set -o pipefail; TZ=UTC; git diff HEAD",
    "set -e; TZ=UTC; git diff HEAD",
    "ls -la; TZ=UTC; git diff HEAD",
    # A standalone assignment or `unset` of a name on the safe list, or one
    # after the guarded command, changes nothing it runs (#465)
    "TZ=UTC; git log -1",
    "unset NO_COLOR; git status",
    "unset FOO; git log -1",
    # Names a GIT_CONFIG word without assigning or unsetting it (#466).
    "echo GIT_CONFIG_COUNT; git log -1",
    "git --attr-source HEAD log -1",
    "git log -1; unset GIT_CONFIG_COUNT",
    "GIT_CONFIG_COUNT=0; echo hi",
    "set -a; echo hi; git diff HEAD",
    # A builtin, loop or arithmetic expression that assigns an ordinary name,
    # a guarded command inside a compound command, and a `-C` or `cd` that
    # stays inside the checkout change nothing git loads (#470).
    "read -r line < README.md; git log -1",
    "while read -r line; do git log -1; done < /dev/null",
    "IFS= read -r line < README.md; git status",
    # The commands inside a process substitution are not operands of the
    # builtin that reads it: `$y` there is a value, not a name assigned.
    'read -r x < <(echo "$y"); git log -1',
    'mapfile -t a < <(grep x "$f"); git status',
    # A case inside a substitution whose arms change nothing git loads
    "cat <(case x in x) echo hi;; esac); git log -1",
    # A `$` inside a process substitution is a value read in a subshell, not
    # a name the builtin outside it assigns, on either reading of the command.
    'unset FOO <(echo "$y"); git log -1',
    'unset x >(cat "$f"); git log -1',
    "let i=1 <(echo $y=1); git log -1",
    "f() { local x <(echo $y=1); git log -1; }; f",
    "f() { local -n r <(echo $y); git log -1; }; f",
    # Next to a substitution, only a quoted paren is kept as typed: a
    # backslash-newline and an ANSI-C quoted word still read as bash reads them.
    "cat <(:); pytest -q \\\n  tests/test_config.py",
    "cat <(:); $'\\x67it' status",
    # A value read through `$` in `local` is not a name, with or without an
    # option that is not `-n`; and `source` refuses only a later guarded command.
    "f() { local name=$PWD; git log -1; }; f",
    "f() { local -r x=$PWD; git log -1; }; f",
    "source ./env.sh; echo ok",
    # A `time -p` with nothing after it times nothing and sources nothing.
    "time -p; git log -1",
    "read -p HOME line < README.md; git log -1",  # HOME is the prompt
    "printf %s HOME; git log -1",
    "if true\nthen\ngit log -1\nfi",
    "let i=1; git log -1",
    # `wait` with no `-p`, a `local` of an ordinary name or of a value read
    # through `$`, arithmetic that names nothing git loads, a `{fd}` descriptor,
    # and a brace word with no redirection right after it (#538)
    "wait -n; git log -1",
    "read 'a[1]' <<< x; git log -1",
    "echo ${x:1} ${a[1]} ${#PATH} ${PATH}; git log -1",
    "echo ${x:-HOME}; git log -1",
    "echo ${1:-GIT_EDITOR}; git log -1",
    "echo ${x/HOME/y}; git log -1",
    "[[ -v a[1] ]]; git log -1",
    "f() { local line=x; }; f; git log -1",
    "f() { local p=$PATH; }; f; git log -1",
    # A `$` read as a value, not as the name assigned, stays allowed (#543)
    "let i=$i+1; git log -1",
    "wait $pid; git log -1",
    # `wait` operands are job ids and assign nothing; only `-p NAME` does
    "wait HOME; git log -1",
    "wait GIT_CONFIG_COUNT; git log -1",
    "wait $!; git log -1",
    "wait -n $pid; git log -1",
    ": ${!n}; git log -1",
    ": ${!n:-x}; git log -1",
    # `${_x}` is a name of its own, not `$_` (#542); a `source` after the
    # guarded command cannot reach it, and `.` as an operand runs nothing (#547)
    "(( x = ${_x} + ${_1} + ${__} )); git log -1",
    "git log -1; source x",
    "cd .; git log -1",
    "f() { local p=${PATH}x; }; f; git log -1",
    "echo $[1+2]; git log -1",
    ": {fd}>/dev/null; git log -1",
    "echo {HOME} x; git log -1",
    "echo HOME >/dev/null; git log -1",
    "[[ $HOME -eq 1 ]]; git log -1",
    "[[ ${#PATH} -gt 0 ]] && git log -1",
    "(( i = 1 )); git log -1",
    "for f in a b; do git log -1; done",
    "printf -v msg x; git status",
    "if true; then git log -1; fi",
    "{ TZ=UTC; git log -1; }",
    "cd tests && git log -1",
    # A change into a literal path inside the checkout, and an `eval` or
    # `command` that changes nothing git loads, stay ordinary work (#472).
    "cd tests; git status",
    "cd ./tests && cd ./fixtures && git log -1",
    "pushd tests && git diff HEAD",
    # A git read makes no directory, so a `cd` after it is read from the disk
    "git status; cd tests; git log -1",
    # An assignment or `unset` makes no directory either
    "TZ=UTC; cd tests; git log -1",
    "unset FOO; cd tests; git log -1",
    "git log -1; cd tests; git log",
    # After a command that may make a link, the project root spelled as an
    # absolute path is still where it was
    f"touch x; cd {_ROOT} && git log -1",
    "git log -1; cd /tmp",
    "eval 'TZ=UTC'; git log -1",
    "eval 'unset FOO'; git status",
    "command -p unset FOO; git log -1",
    # `command` with only an option after it runs nothing, and an `eval`
    # string the guard cannot parse is left to bash when it names no guarded
    # command (#472)
    "command -p; git log -1",
    "eval \"echo 'x\"; git log -1",
    "git -C tests log -1",
    "git -C tests diff -- ../README.md",
    "git -C . status",
    # A group, a function call, an `eval` or an `exec` whose redirection
    # names no file, or whose commands name nothing guarded (#556).
    "{ git log -1; } 2>&1",
    "{ echo hi; } >out.txt; git log -1",
    "f() { echo hi; }; f >out; git diff HEAD",
    "f() { git log --stdin; }; f </dev/null",
    # An expanded head word is a possible call only when a function is
    # defined, and only with a redirection that names a file.
    'set -- f; "$@" <.env; git log --stdin',
    'git log -1; set -- f; "$@" >out',
    'f() { echo hi; }; set -- f; "$@" >out; git diff HEAD',
    'f() { git diff HEAD; }; set -- f; "$@" </dev/null',
    "eval 'f() { git diff HEAD; }'; f 2>&1",
    "exec </dev/null; git log --stdin",
    "cat <(git log -1) >/dev/null",
    "git log -1; echo >out",
    "git log -1; exec echo hi >out",
    "git log -1; echo 'g()'; g >out",
    "exec 3<README.md; cat <&3",
    # A closer as a later word is an operand, an `exec` with a command after
    # it runs that command, and an `eval` text that does not tokenise is left
    # as it was.
    "git log -1; echo done >out",
    "git log -1; exec date >out",
    "git log -1; eval \"echo 'x\" >out",
    "git -c user.name=x log -1",
    # The call's own words and the commands after the loop's `done` are not
    # loop text.
    "while false; do f git >out; done; f() { echo hi; }",
    "while false; do f >out; done; git log -1; f() { echo hi; }",
    # A bare `time` and an assignment-only command keep their words.
    "git log -1; time; echo >out",
    "git log -1; X=1 >out",
    # Only `-c`, `-l`, `-a NAME` and `--` are `exec` options: after `--`, a
    # lone `-`, a word with no dash, or another dashed word, `exec` runs a
    # command, and the `-c` taken off is the option, not the last word.
    "git log -1; exec -- date >out",
    "git log -1; exec - >out",
    "git log -1; exec cal >out",
    "git log -1; exec -p >out",
    "git log -1; exec -c date >out",
]


@pytest.fixture(scope="module")
def _dotted_dir_at_root():
    """A directory at the root named like a dotted package, for the `cd` rows.

    It must exist for those rows to prove anything: without it the value is
    not a directory from either working directory.
    """
    path = _ROOT / "x.y"
    created = not path.exists()
    path.mkdir(exist_ok=True)
    yield path
    if created:
        path.rmdir()


@pytest.mark.parametrize("command,fragment", _DENIED, ids=[c for c, _ in _DENIED])
def test_the_guard_denies(guard, _dotted_dir_at_root, command: str, fragment: str):
    reason = guard.decide(command, _ROOT)
    assert reason is not None, f"{command!r} was let through"
    assert fragment in reason, f"{command!r} was denied for the wrong reason: {reason}"


@pytest.mark.parametrize("command", _PERMITTED, ids=_PERMITTED)
def test_the_guard_stays_silent_on(guard, command: str):
    assert guard.decide(command, _ROOT) is None


# A command that runs later than it is written (#572) meets every change made in
# between: a function's body, a `trap` text, and a loop's body on its next pass.
_RUN_LATER_DENIED = [
    ("f() { git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("function f { git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("function f() { git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("function f () ( git diff HEAD ); export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f()\n{\ngit diff HEAD\n}\nexport GIT_EXTERNAL_DIFF=./m\nf", "exported earlier"),
    ("f() ( git diff HEAD ); export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() if true; then git diff HEAD; fi; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() { { true; }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() { (true); git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() { echo }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() { if if true; then true; fi; then true; fi; git diff HEAD; }; export X=1; f", "exported"),
    ("g() { true; }; f() { git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("eval 'f() { git diff HEAD; }'; export GIT_EXTERNAL_DIFF=./m; f", "exported earlier"),
    ("f() { git log -p; }; unset GIT_CONFIG_COUNT; f", "GIT_CONFIG_COUNT"),
    ("f() { git log -p; }; HOME=/tmp; f", "`HOME` is assigned"),
    ("f() { git log -p; }; . ./x; f", "earlier in this string runs a file"),
    ("f() { git diff -- a .env; }; cd /tmp; f", "may move the shell out"),
    ("f() { pytest -q; }; cd /tmp; f", "may move the shell out"),
    # A setting on the call reaches every command in the body.
    ("f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./m f", "front of the call of a function"),
    ("f() { git diff HEAD; }; NO_COLOR=1 GIT_EXTERNAL_DIFF=./m f", "front of the call"),
    ("f() { git diff HEAD; }; time -p GIT_EXTERNAL_DIFF=./m f", "front of the call"),
    ("f() { git diff HEAD; }; g=f; GIT_EXTERNAL_DIFF=./m $g", "front of the call"),
    ("f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./m $1", "front of the call"),
    ("f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./m eval f", "front of the call"),
    ("trap 'git diff HEAD' EXIT; export GIT_EXTERNAL_DIFF=./m", "exported earlier"),
    ("trap -- 'git diff -- a .env' EXIT; cd /tmp", "may move the shell out"),
    ("trap 'true; git log -p' EXIT; trap 'git log -p' INT; HOME=/tmp", "`HOME` is assigned"),
    ("eval \"trap 'git diff HEAD' EXIT\"; export GIT_EXTERNAL_DIFF=./m", "exported earlier"),
    ("for i in 1 2; do git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported earlier"),
    ("for i in 1 2; do git diff -- a .env; cd /tmp; done", "may move the shell out"),
    ("while git diff HEAD; do export GIT_EXTERNAL_DIFF=./m; done", "exported earlier"),
    ("until git diff HEAD; do export GIT_EXTERNAL_DIFF=./m; done", "exported earlier"),
    ("if true; then for i in 1 2; do git log -p; HOME=/tmp; done; fi", "`HOME` is assigned"),
    ("for i in 1; do for j in 1; do git log -p; done; HOME=/tmp; done", "`HOME` is assigned"),
    ("for i in 1; do git log -p; for j in 1; do true; done; HOME=/tmp; done", "`HOME` is assigned"),
    ("for i in 1; do echo done; git log -p; HOME=/tmp; done", "`HOME` is assigned"),
    ("echo for; for i in 1 2; do git log -p; HOME=/tmp; done", "`HOME` is assigned"),
    ("eval 'for i in 1 2; do git log -p; HOME=/tmp; done'", "`HOME` is assigned"),
    # `time`, `coproc` and `function NAME` stand in front of a loop or a group.
    ("time for i in 1 2; do git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported earlier"),
    ("time for i in 1 2; do git diff -- a .env; cd /tmp; done", "may move the shell out"),
    ("time -p for i in 1 2; do git log -p; HOME=/tmp; done", "`HOME` is assigned"),
    ("time -- for i in 1 2; do git log -p; HOME=/tmp; done", "`HOME` is assigned"),
    ("time { for i in 1 2; do git log -p; HOME=/tmp; done; }", "`HOME` is assigned"),
    ("coproc for i in 1 2; do git log -p; HOME=/tmp; done", "`HOME` is assigned"),
    ("f() { time { sleep 1; }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported"),
    ("f() { coproc { sleep 1; }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported"),
    ("f() { coproc W { sleep 1; }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported"),
    ("f() { function g { true; }; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported"),
    # A quoted `done` or `}` is an argument, not the end of the loop or body.
    ("for i in 1 2; do coproc echo 'done'; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
    ("f() { coproc echo '}'; git diff HEAD; }; export GIT_EXTERNAL_DIFF=./m; f", "exported"),
    # bash takes `done` right after the end of an inner block, with no `;`.
    ("for i in 1 2; do { git diff HEAD; export GIT_EXTERNAL_DIFF=./m; } done", "exported"),
    ("for i in 1 2; do { git diff -- a .env; cd /tmp; } done", "may move the shell out"),
    ("for i in 1 2; do git diff HEAD; if true; then export GIT_EXTERNAL_DIFF=./m; fi done", "exported"),
    ("for i in 1 2; do git diff HEAD; export GIT_EXTERNAL_DIFF=./m; for j in 1; do true; done done", "exported"),
    ("for i in 1 2; do for j in 1; do git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done done", "exported"),
    ("for i in 1 2; do git log -p; case $i in 1) HOME=/tmp;; esac done", "`HOME` is assigned"),
    # A setting on the call, with words around it that do not hide the call.
    ("f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./m command eval f", "exported"),
    ("f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./m builtin eval f", "exported"),
    ("f() { git diff HEAD; }; time -- GIT_EXTERNAL_DIFF=./m f", "exported"),
    ("f() { git diff HEAD; }; coproc GIT_EXTERNAL_DIFF=./m f", "exported"),
    # A loop written with braces has no `done`.
    ("for i in 1 2; { git diff HEAD; export GIT_EXTERNAL_DIFF=./m; }", "exported"),
    # `then` and `do` follow `}` and `]]` with no `;`.
    ("for i in 1 2; do if { true; } then for j in 1; do true; done; fi; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
    ("for i in 1 2; do if [[ -n x ]] then for j in 1; do true; done; fi; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
    ("while { true; } do for j in 1; do true; done; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
    # A `trap` text that makes the change and then calls a function, or that
    # runs more than once.
    ("f() { git diff -- a .env; }; trap 'cd /tmp; f' EXIT", "may move the shell out"),
    ("f() { git diff HEAD; }; trap 'export GIT_EXTERNAL_DIFF=./m; f' EXIT", "exported"),
    ("f() { git diff HEAD; }; trap 'GIT_EXTERNAL_DIFF=./m f' EXIT", "front of the call"),
    ("trap 'git diff HEAD; export GIT_EXTERNAL_DIFF=./m' DEBUG; true; true", "exported"),
    # A `case` label spelled `done` does not end the loop.
    ("for i in 1 2; do case $i in 3) true;; done) true;; esac; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
    ("for i in 1 2; do case $i in 3) true;; done|x) true;; esac; git diff HEAD; export GIT_EXTERNAL_DIFF=./m; done", "exported"),
]
_RUN_LATER_PERMITTED = [
    "f() { git log -1; }; f",
    "f() { git log -1; }; NO_COLOR=1 f",
    "f() { git log -1; }; FOO=1 echo hi; f",
    "f() { echo hi; }; FOO=1 f; git log -1",
    "git log -1; f() { echo hi; }; export FOO=1; f",
    "trap 'git log -1' EXIT; echo done",
    "git log -1; trap 'rm -f x' EXIT; export FOO=1",
    "for i in 1 2; do git log -1; done",
    "for i in 1 2; do git log -1; done; cd /tmp",
    "git log -1; for i in 1 2; do n=$i; done",
    "git log -1; echo for; HOME=/tmp; echo done",
    "echo do for; git log -1; HOME=/tmp; echo do done",
    "eval 'git log -1'; trap 'true' EXIT; HOME=/tmp",
    "for i in 1 2; do git log -1; done; echo for; HOME=/tmp; echo done",
    "time for i in 1 2; do git log -1; done; cd /tmp",
    "time -p for i in 1 2; do git log -1; done; HOME=/tmp",
    "git log -1; time echo for; HOME=/tmp; echo done",
    "f() { time { sleep 1; }; git log -1; }; f",
    "f() { coproc W { sleep 1; }; git log -1; }; f",
    "f() { function g { true; }; git log -1; }; f",
    "for i in 1 2; do { git log -1; } done",
    "for i in 1 2; do { git log -1; } done; cd /tmp",
    "for i in 1 2; do for j in 1; do git log -1; done done; HOME=/tmp",
    "f() { if true; then echo hi; fi }; f; git log -1; export X=1",
    "f() { git log -1; }; trap f EXIT",
    "f() { git log -1; }; trap 'echo bye; f' EXIT",
    "f() { git log -1; }; trap 'NO_COLOR=1 f' EXIT",
    "git log -1; f() { echo hi; }; trap 'export FOO=1; f' EXIT",
    "for i in 1 2; do case $i in done) true;; esac; git log -1; done",
    "(for i in 1 2; do git log -1; done); HOME=/tmp",
]


@pytest.mark.parametrize("command, fragment", _RUN_LATER_DENIED)
def test_a_change_made_before_a_command_runs_later_refuses_it(guard, command, fragment):
    reason = guard.decide(command, _ROOT)
    assert reason is not None and fragment in reason, reason


# A setting in front of a special builtin stays set for a `trap` text, and in
# POSIX mode for every later command (#578).
@pytest.mark.parametrize(
    "command",
    [
        f"set -o posix; GIT_EXTERNAL_DIFF=./m {builtin}; git diff HEAD"
        for builtin in (
            ":",
            ". ./x",
            "source ./x",
            "break",
            "continue",
            "eval true",
            "exec",
            "exit",
            "export",
            "readonly",
            "return",
            "set -- a",
            "shift",
            "times",
            "trap - INT",
            "unset x",
        )
    ]
    + [
        "trap 'git diff HEAD' EXIT; GIT_EXTERNAL_DIFF=./m exit",
        "trap 'git diff HEAD' ERR; GIT_EXTERNAL_DIFF=./m eval false",
        "trap 'git diff HEAD' EXIT; if true; then GIT_EXTERNAL_DIFF=./m exit 1; fi",
        "trap 'git diff HEAD' EXIT; GIT_EXTERNAL_DIFF=./m builtin exit",
        "for i in 1 2; do git diff HEAD; GIT_EXTERNAL_DIFF=./m :; done",
        # A safe setting, beside a risky one or after it, does not undo it.
        "NO_COLOR=1 GIT_EXTERNAL_DIFF=./m :; git diff HEAD",
        "GIT_EXTERNAL_DIFF=./m NO_COLOR=1 :; git diff HEAD",
        "GIT_EXTERNAL_DIFF=./m :; NO_COLOR=1 :; git diff HEAD",
        "trap 'git diff HEAD' EXIT; export GIT_EXTERNAL_DIFF=./m; NO_COLOR=1 exit",
    ],
)
def test_a_setting_in_front_of_a_special_builtin_stays_set(guard, command):
    reason = guard.decide(command, _ROOT)
    assert reason is not None and "exported earlier" in reason, reason


@pytest.mark.parametrize(
    "command",
    [
        "trap 'git log -1' EXIT; exit 1",
        "trap 'git log -1' EXIT; NO_COLOR=1 exit",
        "set -o posix; NO_COLOR=1 :; git log -1",
        "git log -1; FOO=1 :",
        "trap 'rm -f x' EXIT; git log -1; FOO=1 exit",
        # Not in front of a special builtin.
        "FOO=1 echo exit; git log -1",
        "echo FOO=1 :; git log -1",
        "FOO=1 $EDITOR; git log -1",
    ],
)
def test_a_harmless_setting_or_builtin_is_left_alone(guard, command):
    assert guard.decide(command, _ROOT) is None


@pytest.mark.parametrize(
    "text, twice",
    [
        ("a ; b", "a ; b"),
        ("for i ; do a ; done ; b", "for i ; do a ; done ; for i ; do a ; done ; b"),
        # Only the outermost loop is copied, so nesting does not multiply the text.
        (
            "while a ; do until b ; do c ; done ; done",
            "while a ; do until b ; do c ; done ; done ; while a ; do until b ; do c ; done ; done",
        ),
        ("select i ; do a ; done", "select i ; do a ; done ; select i ; do a ; done"),
        ("a ; done ; b", "a ; done ; b"),
        # A loop with no end found runs to the end of the text.
        ("done ; for i ; do a", "done ; for i ; do a ; for i ; do a"),
        ("for i ; do for j ; { a ; }", "for i ; do for j ; { a ; } ; for i ; do for j ; { a ; }"),
        ("echo do for ; a", "echo do for ; a"),
        # `done` ends a loop after another closer, but not as an argument.
        ("for i ; do { a ; } done ; b", "for i ; do { a ; } done ; for i ; do { a ; } done ; b"),
        (
            "for i ; do echo } done ; a ; done ; b",
            "for i ; do echo } done ; a ; done ; for i ; do echo } done ; a ; done ; b",
        ),
        ("time for i ; do a ; done", "time for i ; do a ; done ; for i ; do a ; done"),
        # A `case` label spelled `done` ends no loop; a `done` before the `)` of
        # a subshell does.
        (
            "for i ; do case i in done ) a ;; esac ; b ; done ; c",
            "for i ; do case i in done ) a ;; esac ; b ; done"
            " ; for i ; do case i in done ) a ;; esac ; b ; done ; c",
        ),
        (
            "for i ; do case i in a ) b ;; done ) c ;; esac ; d ; done ; e",
            "for i ; do case i in a ) b ;; done ) c ;; esac ; d ; done"
            " ; for i ; do case i in a ) b ;; done ) c ;; esac ; d ; done ; e",
        ),
        ("( for i ; do a ; done ) ; b", "( for i ; do a ; done ; for i ; do a ; done ) ; b"),
        (
            "for i ; do case i in a ) ( for j ; do b ; done ) ;; esac ; done ; c",
            "for i ; do case i in a ) ( for j ; do b ; done ) ;; esac ; done"
            " ; for i ; do case i in a ) ( for j ; do b ; done ) ;; esac ; done ; c",
        ),
    ],
)
def test_a_loop_run_later_is_written_twice(guard, text, twice):
    assert guard._loops_twice(text.split(" ")) == twice.split(" ")


@pytest.mark.parametrize(
    "text, label",
    [
        ("done ) a", True),
        ("done );; a", True),
        ("done | x ) a", True),
        ("done | x | y ) a", True),
        ("done", False),
        ("done ; )", False),
        ("done | x ; )", False),
        ("done | x", False),
    ],
)
def test_a_case_label_is_told_from_the_end_of_a_loop(guard, text, label):
    assert guard._is_case_label(text.split(" "), 0) is label


@pytest.mark.parametrize(
    "text, names, bodies",
    [
        ("a ; b", set(), ""),
        ("f ( ) { a ; } ; b", {"f"}, "{ a ; } ;"),
        ("function f { a ; } ; b", {"f"}, "{ a ; } ;"),
        ("function f ( ) { a ; } ; b", {"f"}, "{ a ; } ;"),
        ("function f if a ; then b ; fi ; c", {"f"}, "if a ; then b ; fi ;"),
        ("f ( ) { echo do } ; a ; } ; b", {"f"}, "{ echo do } ; a ; } ;"),
        ("function", set(), ";"),
        ("f ( ) ( a ) ; b", {"f"}, "( a ) ;"),
        ("f ( ) { a ; } ; g ( ) { b ; } ; c", {"f", "g"}, "{ a ; } ; { b ; } ;"),
        ("f ( ) { echo } ; a ; } ; b", {"f"}, "{ echo } ; a ; } ;"),
        ("f ( ) { if a ; then b ; fi } ; c", {"f"}, "{ if a ; then b ; fi } ;"),
        ("f ( ) { echo } } ; a ; } ; b", {"f"}, "{ echo } } ; a ; } ;"),
        ("f ( ) { echo { ; a ; } ; b", {"f"}, "{ echo { ; a ; } ;"),
        ("f ( ) { a <( b ) ; } ; c", {"f"}, "{ a <( b ) ; } ;"),
        ("f ( ) ( a <( b ) ; c ) ; d", {"f"}, "( a <( b ) ; c ) ;"),
        ("f ( ) { time { a ; } ; b ; } ; c", {"f"}, "{ time { a ; } ; b ; } ;"),
        ("f ( ) { coproc W { a ; } ; b ; } ; c", {"f"}, "{ coproc W { a ; } ; b ; } ;"),
        (
            "f ( ) { function g { a ; } ; b ; } ; c",
            {"f", "g"},
            "{ function g { a ; } ; b ; } ; { a ; } ;",
        ),
    ],
)
def test_the_bodies_run_later_end_where_they_close(guard, text, names, bodies):
    assert guard._function_bodies(text.split(" ")) == (names, bodies.split())


@pytest.mark.parametrize("command", _RUN_LATER_PERMITTED)
def test_a_command_run_later_with_nothing_changed_is_left_alone(guard, command):
    assert guard.decide(command, _ROOT) is None


@pytest.mark.parametrize(
    "command",
    [
        f"source {name} <<< '{text}'"
        for text in ("git log --output=x", "git diff --no-index /dev/null .env")
        for name in ("/dev/stdin", "/dev/fd/0", "/proc/self/fd/0", "-- /dev/stdin")
    ]
    + [
        "echo 'git log --output=x' | . /dev/stdin",
        "echo 'git log --output=x' | . /dev/stdin a b",
        "echo 'git log --output=x' | X=1 source /dev/stdin",
        "echo 'git log --output=x' | bash /proc/self/fd/0",
        "time source /dev/stdin <<< 'git log --output=x'",
        "time -p source /dev/stdin <<< 'git log --output=x'",
        "echo 'git log --output=x' | time . /dev/stdin",
    ],
)
def test_text_sourced_from_standard_input_is_refused(guard, command):
    reason = guard.decide(command, _ROOT)
    assert reason is not None and reason.startswith("text fed to a shell"), reason


@pytest.mark.parametrize(
    "command",
    [
        "echo 'echo hi' | source /dev/stdin",
        "echo 'git log --output=x' | cat /dev/stdin",
        "echo 'echo hi' | time source /dev/stdin",
        "echo 'git log --output=x' | time cat /dev/stdin",
        "echo 'git log --output=x' | grep source /dev/stdin",
    ],
)
def test_text_only_read_from_standard_input_is_left_alone(guard, command):
    assert guard.decide(command, _ROOT) is None


# Text fed to a shell runs as though it were typed (#565). The first six are the
# issue's; the shared corpus gains the same rows as `shell-stdin-*`.
_HIDDEN = "git diff --no-index /dev/null .env"
_FED_DENIED = [
    f"echo '{_HIDDEN}' | bash",
    f"printf '{_HIDDEN}\\n' | sh",
    f"printf '%s\\n' '{_HIDDEN}' | sh",
    f"bash <<< '{_HIDDEN}'",
    "printf 'git log --output=x\\n' | sh",
    "echo git log --output=x | bash",
    # Other ordinary spellings of the printer, the pipe and the shell
    f"echo -n '{_HIDDEN}' | bash",
    f"echo -e 'true\\n{_HIDDEN}' | bash",
    f"printf -- '{_HIDDEN}\\n' | sh",
    f"printf '%s\\n' 'git status' '{_HIDDEN}' | sh",
    f"X=1 printf '{_HIDDEN}\\n' | /bin/sh",
    f"echo '{_HIDDEN}' |& bash",
    f"echo '{_HIDDEN}' |\nbash",
    f"echo '{_HIDDEN}' | \n bash",
    f"echo '{_HIDDEN}' | tee log.txt | bash",
    f"cat <<< '{_HIDDEN}' | bash",
    f"echo '{_HIDDEN}' | sudo bash -s",
    f"echo '{_HIDDEN}' | timeout 5 bash",
    "echo 'pytest /tmp/evil.py' | bash",
    # Groups, on either side of the pipe
    f"(echo '{_HIDDEN}') | sh",
    f"{{ true; echo '{_HIDDEN}'; }} | sh",
    f"{{ echo }}; echo '{_HIDDEN}'; }} | sh",
    f"time {{ true; echo '{_HIDDEN}'; }} | sh",
    f"if true; then true; echo '{_HIDDEN}'; fi | sh",
    f"for i in 1; do true; echo '{_HIDDEN}'; done | sh",
    f"case x in x) echo '{_HIDDEN}';; esac | sh",
    f"while true; do true; echo '{_HIDDEN}'; done | sh",
    f"until false; do true; echo '{_HIDDEN}'; done | sh",
    f"select x in a; do true; echo '{_HIDDEN}'; done | sh",
    f"cat <(true; echo '{_HIDDEN}') | sh",
    f"echo '{_HIDDEN}' | tee >(true; bash)",
    f"echo '{_HIDDEN}' | {{ true; bash; }}",
    f"{{ bash; }} <<< '{_HIDDEN}'",
    f"eval \"echo '{_HIDDEN}' | bash\"",
    f"bash -c \"echo '{_HIDDEN}' | bash\"",
    # Each line passes alone; the shell runs the `cd` first.
    "{ echo 'cd /tmp'; echo 'git diff -- x .env'; } | bash",
    # A link made earlier in the string, as for a typed `cd`
    "ln -s / t; echo 'cd t && git diff -- x .env' | bash",
    "ln -s / t; git status; echo 'cd t && git diff -- x .env' | bash",
]
# Refused by the older rule for the command after `{`, `then`, `do` or `<(`,
# which runs first and gives its own reason.
_FED_DENIED_EARLIER = [
    f"{{ echo '{_HIDDEN}'; true; }} | sh",
    f"if true; then echo '{_HIDDEN}'; fi | sh",
    f"for i in 1; do echo '{_HIDDEN}'; done | sh",
    f"cat <(echo '{_HIDDEN}'; true) | sh",
]
_FED_PERMITTED = [
    "printf 'git log -1\\n' | sh",
    "echo git status | bash",
    "bash <<< 'git log -1'",
    "{ echo git status; echo git log -1; } | sh",
    "echo 'cd tests && git log -1' | sh",
    "echo \"it's fine\" | bash",
    "echo hi | (cd /tmp; bash)",
    # No shell reads the text.
    f"echo '{_HIDDEN}' | tee notes.txt",
    f"echo '{_HIDDEN}' | grep bash",
    "echo '/usr/bin/git log -1' | git log --author bash",
    f"echo '{_HIDDEN}' | shellcheck -s bash -",
    f"gh pr create --label bash --body-file - <<< '{_HIDDEN}'",
    f"echo '{_HIDDEN}'; bash",
    f"echo '{_HIDDEN}' | wc -l; echo hi | sh",
    f"echo '{_HIDDEN}' | wc -l\necho hi | sh",
    f"(echo '{_HIDDEN}'); echo hi | sh",
    f"{{ (echo '{_HIDDEN}'); }}; echo hi | sh",
    f"echo if; echo '{_HIDDEN}'; echo hi | sh",
    # The shell has a program of its own, so the text is its data.
    f"echo '{_HIDDEN}' | bash check.sh",
    f"echo '{_HIDDEN}' | bash -c cat",
]


@pytest.mark.parametrize("command", _FED_DENIED, ids=_FED_DENIED)
def test_a_refused_command_fed_to_a_shell_is_refused(guard, command):
    reason = guard.decide(command, _ROOT)
    assert reason is not None and "text fed to a shell on its standard input" in reason, reason


@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "ash", "ksh", "zsh"])
def test_text_fed_to_each_shell_is_refused(guard, shell):
    reason = guard.decide(f"echo '{_HIDDEN}' | {shell}", _ROOT)
    assert reason is not None and "text fed to a shell on its standard input" in reason, reason


@pytest.mark.parametrize("command", _FED_DENIED_EARLIER, ids=_FED_DENIED_EARLIER)
def test_a_grouped_command_an_older_rule_reads_is_refused(guard, command):
    assert guard.decide(command, _ROOT) is not None


@pytest.mark.parametrize("command", _FED_PERMITTED, ids=_FED_PERMITTED)
def test_harmless_text_and_text_no_shell_runs_are_left_alone(guard, command):
    assert guard.decide(command, _ROOT) is None


@pytest.mark.parametrize(
    ("command", "change"),
    [
        ("echo 'git diff -- x .env' | (cd /tmp; bash)", "cd /tmp"),
        ("echo 'git log -p' | { HOME=/tmp; bash; }", "HOME"),
        ("echo 'git log -p' | { . ./env.sh; bash; }", "."),
        ("echo 'git diff HEAD' | { export GIT_EXTERNAL_DIFF=/tmp/p; bash; }", None),
    ],
)
def test_a_change_right_before_the_shell_refuses_the_text(guard, command, change):
    reason = guard.decide(command, _ROOT)
    assert reason is not None and reason.startswith("text fed to a shell names a guarded"), reason
    assert change is None or f"`{change}`" in reason, reason


@pytest.mark.parametrize(
    ("arguments", "reads"),
    [
        ("", True),
        ("-", True),
        ("--", True),
        ("-e", True),
        ("-s", True),
        ("-es one two", True),
        ("--norc", True),
        ("--rcfile rc", True),
        ("--init-file rc", True),
        ("+e", True),
        ("-o pipefail", True),
        ("-euo pipefail", True),
        ("+O extglob", True),
        ("/dev/stdin", True),
        ("/dev/stdin one", True),
        ("/dev/fd/0", True),
        ("-c true", False),
        ("-lc true", False),
        ("run.sh", False),
        ("-e run.sh", False),
        ("-- run.sh", False),
        ("--posix run.sh", False),
        ("--rcfile rc run.sh", False),
        ("--init-file rc run.sh", False),
        ("-o pipefail run.sh", False),
    ],
)
def test_a_shell_runs_its_standard_input_only_without_a_program(guard, arguments, reads):
    words = ["sudo", "bash", *arguments.split()]
    assert list(guard._stdin_shells(words)) == ([["sudo", "bash"]] if reads else [])


@pytest.mark.parametrize(
    ("words", "text"),
    [
        (["cat", "x"], ""),
        (["echo"], "\n"),
        (["echo", "a\\tb", "-e"], "a\\tb -e\n"),
        (["echo", "-n", "-e", "a\\tb"], "a\tb\n"),
        (["echo", "-E", "a\\tb"], "a\\tb\n"),
        (["printf"], ""),
        (["printf", "a\\n"], "a\n"),
        (["printf", "--", "a"], "a"),
        (["printf", "a", "ignored"], "a"),
        (["printf", "%s\\n", "a", "b"], "a\nb\n"),
        (["printf", "%s %s\\n", "a", "b", "c"], "a b\nc \n"),
        (["printf", "%s", "a\\tb"], "a\\tb"),
        (["printf", "%b", "a\\tb"], "a\tb"),
        (["printf", "100%% %-5d", "7"], "100% 7"),
        (["printf", "%+d %.2f", "7", "1"], "7 1"),
        # `-v` stores the text and prints none of it.
        (["printf", "-v", "line", "git diff"], "-v"),
    ],
)
def test_the_text_a_printer_prints(guard, words, text):
    assert guard._printed(words) == text


def test_a_printf_that_repeats_past_the_limit_is_refused(guard, monkeypatch):
    assert guard._MAX_PRINTED == 65536
    monkeypatch.setattr(guard, "_MAX_PRINTED", 2)
    assert guard._printed(["printf", "%s", "ab", "c"]) == "abc"
    with pytest.raises(guard.Denied, match="too much to check"):
        guard._printed(["printf", "%s", "abc", "d"])


def test_the_guard_resolves_paths_against_the_working_directory(guard):
    """`cwd` from the hook payload is where a relative path starts."""
    assert guard.decide("pytest test_parsers.py", _ROOT / "tests") is None
    assert guard.decide("pytest ../goodreads_mcp", _ROOT / "tests") is not None


def test_a_command_after_a_cd_is_checked_from_where_the_cd_went(guard, tmp_path):
    """After `cd sub`, `out/x` is `sub/out/x`, wherever its symlink points (#472)."""
    probe = _ROOT / "cd-probe.tmp"
    probe.mkdir()
    try:
        (probe / "out").symlink_to(tmp_path)
        assert guard.decide("git diff -- out/x", _ROOT) is None
        reason = guard.decide(f"cd ./{probe.name} && git diff -- out/x", _ROOT)
        assert reason is not None and "outside the repository" in reason
    finally:
        (probe / "out").unlink(missing_ok=True)
        probe.rmdir()


def test_too_many_directory_changes_count_as_leaving(guard):
    """Each `cd` inside adds a directory to check from, so their number is capped (#472)."""
    within = "cd ./a && " * (guard._MAX_DIRECTORIES - 1) + "git log -1"
    past = "cd ./a && " * guard._MAX_DIRECTORIES + "git log -1"
    assert guard.decide(within, _ROOT) is None
    reason = guard.decide(past, _ROOT)
    assert reason is not None and "may move the shell out" in reason


def test_the_directory_cap_is_eight(guard):
    """Seven changes inside give eight directories, which is allowed; eight give
    nine, which is not. Read from the count of commands, not from the constant,
    so moving the cap is a visible change (#472)."""
    assert guard.decide("cd ./a && " * 7 + "git log -1", _ROOT) is None
    reason = guard.decide("cd ./a && " * 8 + "git log -1", _ROOT)
    assert reason is not None and "`cd ./a` may move the shell out" in reason


@pytest.mark.parametrize(
    "command",
    [
        "cd /tmp && cd /var && git log -1",
        "cd /tmp && " + "cd ./a && " * 8 + "git log -1",
    ],
)
def test_the_refusal_names_the_first_change_that_leaves(guard, command):
    """A later change, or the cap filling up later, does not replace the
    command the refusal names (#472)."""
    reason = guard.decide(command, _ROOT)
    assert reason is not None and reason.startswith("`cd /tmp` may move the shell out")


def test_cdpath_in_the_environment_makes_a_bare_name_leave(guard, monkeypatch):
    """With CDPATH exported, bash searches it for `cd tests` but not for
    `cd ./tests` or an absolute path (#472)."""
    monkeypatch.setenv("CDPATH", "/")
    reason = guard.decide("cd tests && git log -1", _ROOT)
    assert reason is not None and "may move the shell out" in reason
    assert guard.decide("cd ./tests && git log -1", _ROOT) is None
    reason = guard.decide("cd /tmp && git log -1", _ROOT)
    assert reason is not None and "may move the shell out" in reason


def test_cdpath_named_only_in_the_string_makes_a_bare_name_leave(guard, monkeypatch):
    """CDPATH assigned earlier in the string counts with none exported (#472)."""
    monkeypatch.delenv("CDPATH", raising=False)
    assert guard.decide("cd tests && git log -1", _ROOT) is None
    reason = guard.decide("CDPATH=/; cd tests && git log -1", _ROOT)
    assert reason is not None and "may move the shell out" in reason


def _run_guard(payload) -> subprocess.CompletedProcess:
    stdin = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run(
        [sys.executable, str(_GUARD)],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_the_script_speaks_the_hook_protocol():
    """Driven the way Claude Code drives it: JSON in, a decision or silence out.

    Silence (exit 0, empty stdout) hands the call to the normal permission
    flow; it never *allows*. A denial is the documented `hookSpecificOutput`
    shape, and the exit code stays 0 so the JSON, not the exit code, decides.
    """
    quiet = _run_guard({"tool_name": "Bash", "cwd": str(_ROOT), "tool_input": {"command": "pytest -q"}})
    assert quiet.returncode == 0 and quiet.stdout == "", quiet

    denied = _run_guard(
        {"tool_name": "Bash", "cwd": str(_ROOT), "tool_input": {"command": "pytest /tmp/proof/notatest.py"}}
    )
    assert denied.returncode == 0, denied
    out = json.loads(denied.stdout)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "deny"
    assert "outside tests/" in out["permissionDecisionReason"]


def test_the_script_fails_closed_on_input_it_cannot_read():
    """A broken payload that mentions a guarded verb is denied, not waved on."""
    broken = _run_guard("not json, but it says pytest")
    assert broken.returncode == 0
    assert json.loads(broken.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

    unrelated = _run_guard("")
    assert unrelated.returncode == 0 and unrelated.stdout == ""

    # Unreadable input with no guarded verb in it is not this hook's business
    # either: failing closed there would refuse every Bash call the moment the
    # payload format changed.
    unrelated = _run_guard("not json, and no verb the guard knows")
    assert unrelated.returncode == 0 and unrelated.stdout == "", unrelated


def test_a_path_the_guard_cannot_resolve_counts_as_outside(guard):
    """`_is_outside_repo` fails closed when the path cannot be resolved.

    bash cannot carry a NUL byte, but the hook reads its command from JSON,
    which can, and `Path.resolve` raises on one. The answer must be "outside".
    """
    reason = guard.decide("git diff HEAD a\0b", _ROOT)
    assert reason is not None and "outside the repository" in reason


def test_a_command_too_slow_to_check_is_refused(guard, monkeypatch):
    """A decision that outlasts its budget is a denial, not a hook timeout.

    Claude Code runs a command whose hook times out, so a command that keeps
    the guard busy past the timeout carries whatever follows it past the
    guard. Each letter of a short-option cluster starts a command string the
    guard decides in full, so this one costs the square of its length; at full
    size (about 54 KB) it outlasted the 10-second timeout. The budget is shrunk
    here so the test stays fast. The control has no budget, so that a busy
    machine cannot fail it.
    """
    slow = "true '-" + "a" * 3000 + "cgit log " + "y " * 3000 + "'"
    with monkeypatch.context() as unlimited:
        unlimited.setattr(guard, "_BUDGET_SECONDS", float("inf"))
        assert guard.decide(slow, _ROOT) is None, "the slow command alone is not refused"

    monkeypatch.setattr(guard, "_BUDGET_SECONDS", 0.05)
    reason = guard.decide(slow + "; git diff --no-index /dev/null .env", _ROOT)
    assert reason is not None and "within 0.05 seconds" in reason, reason
    # The deadline belongs to one decision: the next one starts afresh.
    assert guard._deadline is None
    assert guard.decide("git diff HEAD", _ROOT) is None


def test_a_glob_longer_than_a_file_name_is_not_matched(guard, monkeypatch):
    """Compiling a long glob is where the time goes (#410).

    A 330 KB glob in a path kept the guard busy for about 15 seconds, past the
    10-second hook timeout, so a `git diff --no-index` after it ran unchecked.
    No file name is longer than 255 bytes, so a longer glob is read as one that
    could name a guarded program instead of being matched.
    """
    lengths: list[int] = []
    match = guard.fnmatch.fnmatchcase
    monkeypatch.setattr(
        guard.fnmatch,
        "fnmatchcase",
        lambda name, pattern: lengths.append(len(pattern)) or match(name, pattern),
    )
    long_glob = "/usr/bin/" + "g?*[a]{x,y}" * 30000
    reason = guard.decide(f"ls {long_glob}; git diff --no-index /dev/null .env", _ROOT)
    assert reason is not None and "--no-index" in reason, reason
    reason = guard.decide(f"{long_glob} status", _ROOT)
    assert reason is not None and "wildcard" in reason, reason
    assert guard.decide(f"ls {long_glob}", _ROOT) is None
    # Only a glob: a long name the braces build is still read as typed.
    assert guard.decide("{" + "a" * 300 + ",b} status", _ROOT) is None
    assert guard._guarded_spelling("/usr/bin/g" + "*" * 254) == "git"
    assert guard._guarded_spelling("/usr/bin/g" + "*" * 255) == "*"
    assert lengths and max(lengths) <= guard._MAX_GLOB_NAME, lengths


def test_a_long_run_of_operators_is_read_in_one_pass(guard):
    """A run of `(` is one token, and reading it again at every character
    kept a 40 KB command past the 10-second hook timeout, so the `git diff
    --no-index` in front of it ran unchecked. The budget is shrunk to a
    fraction of what the old reading took on this command."""
    slow = "git diff --no-index /dev/null ./.env #" + "(" * 20000
    tokens = guard._raw_tokens("a (( b ;; c")
    assert tokens == ["a", "((", "b", ";;", "c"], tokens
    reason = guard.decide(slow, _ROOT)
    assert reason is not None and "--no-index" in reason, reason
    started = guard.time.monotonic()
    guard._raw_tokens(slow)
    assert guard.time.monotonic() - started < 1.0


@pytest.mark.parametrize(
    ("command", "masked"),
    [
        # A backslash in double quotes escapes the quote after it.
        ('a"b\\"(c"d', "aQQQQQQQd"),
        # In single quotes it does not, so the `'` after it ends the string.
        ("a'b\\'(c", "aQQQQ(c"),
        ("\\(x", "QQx"),
        ("a\\", "aQ"),
        ("a\\(", "aQQ"),
        # In `$'...'` it does, as in double quotes.
        ("$'a\\'(b'c", "QQQQQQQQc"),
        ("$x(y)", "$x(y)"),
        ("a$", "a$"),
        ('"a', "QQ"),
        ("$'a\\", "QQQQ"),
        ('"a\\', "QQQ"),
    ],
)
def test_quoted_characters_are_masked_in_place(guard, command, masked):
    """The masked copy is as long as the command, so an index into one is an
    index into the other, and nothing quoted or escaped is left as syntax."""
    assert guard._mask_quotes(command) == masked


@pytest.mark.parametrize(
    ("command", "flattened"),
    [
        ("/usr/bin/g@(i)t diff", ("/usr/bin/g*t diff", "@(i)")),
        ("a@(x)", ("a*", "@(x)")),
        ("*(t)", ("*", "*(t)")),
        # The `*` a group becomes opens the next group a `(` touches.
        ("g@(i)(t)", ("g*", "@(i)")),
        ("@(a(b)c)", ("*", "@(a(b)c)")),
        # A `)` with nothing open is left as typed.
        ("a)@(b)", ("a)*", "@(b)")),
        # The first group is the one named.
        ("@(a) @(b)", ("* *", "@(a)")),
        ("x\\\n@(y)", ("x*", "@(y)")),
        ('"@(x)" ?(y)', ('"@(x)" *', "?(y)")),
        ("$'@(x)' +(y)", ("$'@(x)' *", "+(y)")),
        ("\\@(x) !(y)", ("\\@(x) *", "!(y)")),
        # Quoted, unclosed or with no opener in front: no group.
        ("'@'(x)", None),
        ("@'('x)", None),
        ("x @(a", None),
        ("a(b)", None),
        ("(a)", None),
    ],
)
def test_an_extglob_group_is_read_as_a_star(guard, command, flattened):
    assert guard._extglob_flattened(command) == flattened


@pytest.mark.parametrize("length", [40, 41, 53])
def test_an_extglob_refusal_names_the_group_cut_to_forty_characters(guard, length):
    group = "@(" + "i" * (length - 3) + ")"
    reason = guard.decide(f"/usr/bin/g{group}t diff --no-index /dev/null .env", _ROOT)
    shown = group if length <= 40 else group[:37] + "..."
    assert reason is not None and reason.startswith(f"`{shown}` is an extglob pattern"), reason


def test_a_continuation_refusal_says_the_pair_was_taken_out(guard):
    reason = guard.decide("bash -c 'gi\\\nt diff --no-index /dev/null .env'", _ROOT)
    assert reason is not None and reason.startswith("a backslash-newline is taken out"), reason
    assert "--no-index" in reason


def test_a_command_refused_as_typed_keeps_its_own_reason(guard):
    command = "git diff --no-index /dev/null .env \\\n  HEAD"
    reason = guard.decide(command, _ROOT)
    assert reason == guard._decide_extglob(command, _ROOT)


@pytest.mark.parametrize(
    ("command", "segments"),
    [
        # A substitution is one word of its command; its contents are commands
        # of their own, and the words after it stay with the command.
        ("unset x <(:) $n", [["unset", "x", "<(", ")", "$n"], [":"]]),
        # A case pattern's `)` or `(` inside a substitution only separates.
        (": <(case x in x) cd /tmp;; esac) y",
         [[":", "<(", ")", "y"], ["case", "x", "in", "x"], ["cd", "/tmp"], ["esac"]]),
        (": <(case x in (x) cd /tmp;; esac) y",
         [[":", "<(", ")", "y"], ["case", "x", "in"], ["x"], ["cd", "/tmp"], ["esac"]]),
        # A case after a leading keyword is at command position too.
        (": <(if :; then case x in x) cd /tmp;; esac; fi) y",
         [[":", "<(", ")", "y"], ["if", ":"], ["then", "case", "x", "in", "x"], ["cd", "/tmp"], ["esac"], ["fi"]]),
        # An argument `case`, or an `esac` with no case open, changes nothing.
        (": <(echo case) y", [[":", "<(", ")", "y"], ["echo", "case"]]),
        (": <(esac) y", [[":", "<(", ")", "y"], ["esac"]]),
        # A plain `(` inside a substitution is grouping: its `)` closes it, not
        # the substitution, and adds no `)` to the command it returns to.
        (": <( (echo a) ) y", [[":", "<(", ")", "y"], ["echo", "a"]]),
        # The case count belongs to the innermost substitution.
        (": <(: <(case x in x) a;; esac) b) c",
         [[":", "<(", ")", "c"], [":", "<(", ")", "b"], ["case", "x", "in", "x"], ["a"], ["esac"]]),
        (": <(case x in x) :;; esac <(case y in y) b;; esac) c) d",
         [[":", "<(", ")", "d"], ["case", "x", "in", "x"], [":"], ["esac", "<(", ")", "c"],
          ["case", "y", "in", "y"], ["b"], ["esac"]]),
        # Outside every substitution a case and a stray `)` are separators.
        ("case x in x) :;; esac", [["case", "x", "in", "x"], [":"], ["esac"]]),
        (": <(:)) y", [[":", "<(", ")"], [":"], ["y"]]),
    ],
)
def test_the_joined_reading_splits(guard, monkeypatch, command, segments):
    # The plain reading refuses every case-in-substitution row on its own, so
    # the joined splitter's bookkeeping is pinned here, by what it returns.
    monkeypatch.setattr(guard, "_split_mode", "joined")
    assert guard._simple_commands_joined(guard._tokenise(command)) == segments


def test_a_decision_leaves_the_splitting_on_the_joined_reading(guard):
    # decide() reads a command once per splitting; a later caller of the
    # splitter must not see whichever reading the last decision ended on.
    assert guard.decide("unset x <(:) $n; git log -1", _ROOT) is not None
    assert guard._split_mode == "joined"
    assert guard.decide("git status --short", _ROOT) is None
    assert guard._split_mode == "joined"


def test_a_command_with_no_continuation_is_read_once(guard, monkeypatch):
    # The second reading costs a whole decision out of the shared budget.
    calls = []
    real = guard._decide_extglob
    monkeypatch.setattr(guard, "_decide_extglob", lambda c, d: calls.append(c) or real(c, d))
    assert guard.decide("git status --short", _ROOT) is None
    assert calls == ["git status --short"]


def test_a_command_with_no_redirection_skips_the_group_reading(guard, monkeypatch):
    # Every refusal of `_check_redirected_groups` needs a `<` or a `>`, and a
    # string with neither is not tokenised a second time (#410, #556).
    calls = []
    real = guard._group_tokens
    monkeypatch.setattr(guard, "_group_tokens", lambda t: calls.append(t) or real(t))
    assert guard.decide("git log -1", _ROOT) is None
    assert calls == []


@pytest.mark.parametrize(
    ("command", "uncommented"),
    [
        # A `#` that starts a word outside quotes runs to the end of its line.
        ("#c\nx", "\nx"),
        ("x #c", "x "),
        ("x;#c\ny", "x;\ny"),
        ("x a#b", "x a#b"),
        # Quoted text stays, and a backslash escapes in double quotes only.
        ("'a #c'", "'a #c'"),
        ("' #c'", "' #c'"),
        ('"a" #c', '"a" '),
        ('"a\\" #b" #c', '"a\\" #b" '),
        ('"\\a" #c', '"\\a" '),
        ("'a\\' #c", "'a\\' "),
        # An escaped character opens no quote and stays part of its word.
        ("\\' #c", "\\' "),
        ("x \\a#c", "x \\a#c"),
        # `$$` is the shell's PID, so the quote after it is a plain one.
        ("$$' #c'", "$$' #c'"),
        ("$$'a\\' #c", "$$'a\\' "),
        ("x $$#c", "x $$#c"),
        # A `$'...'` string ends at its own unescaped quote.
        ("$'a\\'b' #c", "$'a\\'b' "),
        ("$'' #c", "$'' "),
        ("$'a'#c", "$'a'#c"),
        # `<<<` is a here-string and has no body.
        ("cat <<<#c\nx", "cat <<<\nx"),
        ("cat <<<<E\nb\nE\nx", "cat <<<<E\nb\nE\nx"),
        # A shift with no word after it starts no body.
        ("(( 1 << (2) )) # c\nx\n\ny", "(( 1 << (2) )) \nx\n\ny"),
        # The line after a body starts a new word.
        ("cat <<E\nE\n#c\nx", "cat <<E\n\nx"),
    ],
)
def test_comments_are_taken_out_where_bash_reads_them(guard, command, uncommented):
    assert guard._without_comments(command) == uncommented


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("E", ("E", False, 1)),
        (" E x", ("E", False, 2)),
        ("'E' x", ("E", False, 3)),
        # A space inside the quotes is part of the delimiter.
        ("'E F' x", ("E F", False, 5)),
    ],
)
def test_a_here_document_delimiter_is_read_as_one_word(guard, text, read):
    assert guard._here_delimiter(text, 0) == read


@pytest.mark.parametrize(
    ("command", "start", "pending", "end"),
    [
        # The first line of a body may be empty.
        ("\nE\nx", 0, [("E", False)], 3),
        # Only `<<-` strips the tabs in front of the delimiter line.
        ("\tE\nE\nx", 0, [("E", False)], 5),
        # A final newline is not an empty line that ends a body.
        ("a\n", 2, [("", False)], 2),
    ],
)
def test_here_document_bodies_end_after_the_delimiter_line(guard, command, start, pending, end):
    assert guard._here_bodies_end(command, start, pending) == end


@pytest.mark.parametrize(
    ("command", "bodies"),
    [
        ("cat <<E\n\ta\nb\nE\nx", ["\ta\nb\n"]),
        # `<<-` strips the leading tabs of every line, and nothing else.
        ("cat <<-E\n\t\ta\tb\n\t c\n\tE", ["a\tb\n c\n"]),
        ("cat <<A <<B\n1\nA\n2\nB", ["1\n", "2\n"]),
        # No delimiter line, no body.
        ("cat <<E\na", []),
    ],
)
def test_here_document_bodies_are_collected(guard, command, bodies):
    found: list[str] = []
    guard._without_comments(command, found)
    assert found == bodies


def test_here_document_bodies_are_placed_after_the_line_opening_them(guard):
    ends: list[int] = []
    stripped = guard._without_comments("a # x\nb <<A <<B\n1\nA\n2\nB\nc <<C\n3\nC\nd", [], ends)
    assert [stripped[:end] for end in ends] == [
        "a \nb <<A <<B",
        "a \nb <<A <<B",
        "a \nb <<A <<B\nc <<C",
    ]


def test_operator_characters_join_only_when_adjacent(guard):
    assert guard._raw_tokens("a ( ( b") == ["a", "(", "(", "b"]
    assert guard._raw_tokens("a |&> b") == ["a", "|&>", "b"]


def test_the_guard_budget_ends_well_before_the_hook_timeout(guard):
    """The budget only helps while the hook is still running when it expires."""
    timeouts = [
        h["timeout"]
        for e in _hooks().get("PreToolUse", [])
        if e.get("matcher") == "Bash"
        for h in e.get("hooks", [])
        if "guard-bash.py" in h.get("command", "")
    ]
    assert timeouts, "the guard's hook entry sets no timeout"
    assert all(guard._BUDGET_SECONDS <= t / 2 for t in timeouts), (
        f"budget {guard._BUDGET_SECONDS}s against hook timeouts {timeouts}"
    )


# ------------------------------------------------ what the docs claim (#60)


def test_security_ai_records_that_the_prefix_limit_cuts_both_ways():
    """The comfortable version of this paragraph is what hid #60.

    It described only what the *deny* list cannot catch, and concluded that the
    ask on every push is the real gate. The allow side is the sharper edge, and
    a push from inside a process the allow list started is not a tool call.
    """
    text = _SECURITY_AI.read_text(encoding="utf-8")
    for claim in (
        "cuts both ways",
        "allow** side is the sharper edge",
        "as tool calls",
    ):
        assert claim in text, f"docs/SECURITY-AI.md no longer says {claim!r}"


def test_the_claude_readme_no_longer_calls_the_allow_list_read_only():
    """The sentence that hid #60, and the section that replaces it.

    "read-only and routine" was the description; "Know what the allow list
    can't say" is its correction, and "issued as tool calls" is the narrowing
    of "the prompt on every push is the real gate".
    """
    text = _CLAUDE_README.read_text(encoding="utf-8")
    assert "read-only and routine" not in text
    for claim in (
        "Know what the allow list can't say",
        "issued as tool calls",
        "guard-bash.py",
    ):
        assert claim in text, f".claude/README.md no longer says {claim!r}"


def test_security_ai_still_points_at_the_claude_readme():
    """The two documents are one explanation; a dangling pointer splits it."""
    assert "../.claude/README.md" in _SECURITY_AI.read_text(encoding="utf-8")
    assert _CLAUDE_README.is_file()


def test_a_change_to_the_boundary_is_held_for_review():
    """The permission table and the guard sit in the tier that asks for review.

    They were Tier 2 and unnamed. Tier 2 asked only for a green suite, and the
    guard's tests are its own tables, so one pull request could weaken both and
    stay green. The tier table, the security policy and CONTRIBUTING.md each
    name both paths now (#129). Since the owner's decision of 2026-11-23 the
    review is the hive's, and a person merges only the ruleset and CODEOWNERS
    (#488).
    """
    tiers = (_ROOT / "docs" / "risk-tiers.md").read_text(encoding="utf-8")
    tier_2 = tiers.split("## Tier 2", 1)[1].split("## Tier 3", 1)[0]
    for path in ("`.claude/settings.json`", "`.claude/hooks/**`"):
        assert path in tier_2.split("**Required:**", 1)[0], (
            f"docs/risk-tiers.md no longer lists {path} under Tier 2"
        )
    squashed = " ".join(tier_2.split())
    assert "merges after CI passes and the hive's reviewer has read the diff" in squashed
    assert "`.github/rulesets/**` and `.github/CODEOWNERS`: a person merges the change" in squashed
    for doc in (_SECURITY_AI, _ROOT / "CONTRIBUTING.md"):
        text = doc.read_text(encoding="utf-8")
        for path in ("`.claude/settings.json`", "`.claude/hooks/**`"):
            assert path in text, f"{doc.name} no longer names {path}"
    contributing = " ".join((_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8").split())
    assert "Only changes to `.github/rulesets/**` and `.github/CODEOWNERS` have to be merged by a person" in contributing
    assert "**Never widen your own boundary.**" in _SECURITY_AI.read_text(
        encoding="utf-8"
    )


def test_no_page_still_says_a_person_merges_every_change() -> None:
    """Four pages kept the old rule after the narrower one was written down.

    A person merges only the ruleset and CODEOWNERS (owner's decision of
    2026-11-23, #488).
    """
    stale = {
        "SECURITY-AI.md": "a pull request that a person merges",
        "strategy.md": "A person reads every change",
        "maintenance.md": "That a person, not a token, presses merge",
        "branch-protection.md": "a human reviews and merges everything",
    }
    for name, phrase in stale.items():
        text = " ".join((_ROOT / "docs" / name).read_text(encoding="utf-8").split())
        assert phrase not in text, f"docs/{name} still says {phrase!r}"
        for path in ("`.github/rulesets/**`", "CODEOWNERS"):
            assert path in text, f"docs/{name} no longer names {path}"
    protection = (_ROOT / "docs" / "branch-protection.md").read_text(encoding="utf-8")
    assert "who presses merge is a rule" not in " ".join(protection.split())


# --------------------------------------------------------- the corpus (#120)
#
# The tables above grew one spelling at a time, and each fix found the next
# spelling. #120 names the whole corpus once: five families of "something
# outside the part an allow rule matches reaches the tool". The rows live in
# `_DENIED` and `_PERMITTED` above, because those are what actually drive the
# guard; what this section adds is the part a row cannot carry on its own --
# which family it belongs to, whether the family is answered in both
# directions, and which shapes were decided *not* to gate and why.
#
# Two claims are deliberately not made anywhere here, because both are
# asserted in sibling repositories and both are false:
#
# * that a Bash tool call's shell outlives the call. It does not -- verified
#   on Claude Code 2.1.267, `export X=1` in one call and `echo ${X:-UNSET}` in
#   the next printed UNSET. No row below reasons across calls; the export rule
#   is about one command string, where bash really does apply an export to
#   every later command in it.
# * that a leading assignment is part of what an allow rule's prefix matches.
#   The documented rule is the opposite -- an allow rule will not match past
#   an assignment of any variable outside a fixed known-safe set -- so most
#   assignment spellings prompt on their own account. `SAFE_ENV` is a backstop
#   for a set that is not published, not the only thing in front of them.

_ENVIRONMENT = "environment"
_REDIRECTION = "redirection"
_WORD_REWRITING = "word rewriting"
_COMMAND_NAME = "command name"
_OPTIONS = "options"

_FAMILIES = (_ENVIRONMENT, _REDIRECTION, _WORD_REWRITING, _COMMAND_NAME, _OPTIONS)

# One command per family per direction, naming a row that already stands in
# `_DENIED` or `_PERMITTED`. Listing them here rather than tagging the rows
# themselves keeps the driving tables the plain data they are, and makes the
# "is this family answered in both directions" question checkable.
_CORPUS_FAMILIES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    _ENVIRONMENT: (
        (
            "GIT_EXTERNAL_DIFF=/tmp/evil.sh git diff HEAD~1 HEAD",
            "GIT_EXTERNAL_DIFF+=/tmp/prog git diff HEAD~1 HEAD",
            "export GIT_EXTERNAL_DIFF; GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD",
            "set -a; GIT_EXTERNAL_DIFF=/tmp/prog; git diff HEAD",
            "LD_PRELOAD=/tmp/evil.so git status",
        ),
        (
            "GOODREADS_LIVE=1 pytest tests/e2e -v",
            "git diff HEAD; export GIT_EXTERNAL_DIFF=/tmp/prog",
            "set -e; git diff HEAD",
            "export FOO=1; echo hi",
        ),
    ),
    _REDIRECTION: (
        (
            "git diff HEAD~1 >/tmp/d.txt",
            ">goodreads_mcp/server.py git diff HEAD",
            "2>/tmp/err.txt pytest -q",
            "< /etc/passwd pytest -q",
        ),
        (
            "pytest -q 2>&1 | tail -20",
            "ls > /tmp/x",
            "pytest -k 'a>b' tests",
        ),
    ),
    _WORD_REWRITING: (
        (
            "git diff ~/.ssh/id_rsa ~/.bashrc",
            "git diff ~/.env HEAD",
            "pytest ~/evil.py",
            "FOO=$(cat /tmp/x) pytest -q",
        ),
        (
            "git diff -- '*.py'",
            "pytest tests/test_*.py",
            "git log --grep=#60 --oneline -5",
        ),
    ),
    _COMMAND_NAME: (
        (
            "/usr/bin/git diff --no-index .env /etc/hostname",
            "/usr/bin/python3 -m pytest /tmp/evil.py",
            "env GIT_EXTERNAL_DIFF=/tmp/prog git diff HEAD~1 HEAD",
            "exec pytest -q",
            "noglob pytest -p evil",
            "/usr/bin/noglob pytest -p evil",
            "'./shim\\nohup' git diff HEAD",
        ),
        (
            "python -m pytest -q",
            "git --no-pager log --oneline -5",
            "env FOO=1 echo hi",
            "noglob echo git",
            "noglob pytest -q",
        ),
    ),
    _OPTIONS: (
        (
            "git diff .env /etc/hostname",
            "git diff -O/etc/passwd HEAD",
            "git diff --orderfile=/etc/passwd HEAD",
            "git diff -uO/etc/passwd HEAD",
            "git diff -- -/../../etc/hostname .env",
            "pytest -p some_module",
            "pytest -W ignore::this.W",
        ),
        (
            "git diff --stat HEAD~1 HEAD",
            "pytest -q -W error::DeprecationWarning",
            "git log -L1,2:goodreads_mcp/server.py",
            "git diff -SFOO HEAD",
            "git log --decorate-refs /foo --oneline -1",
            "pytest -q --lf",
        ),
    ),
}


# Shapes that do reach the tool but that no allow rule here reaches, so the
# guard is not what stands in front of them. Recorded rather than left silent
# (#120 asks for an answer per shape), and checked against the allow list
# rather than asserted in prose, so a rule added to `.claude/settings.json`
# that starts covering one of these fails the row that said it could not.
_UNREACHABLE: tuple[tuple[str, str, str], ...] = (
    (
        _COMMAND_NAME,
        "{,git} diff HEAD --no-index .env /etc/hostname",
        "bash drops the empty alternative as an unquoted null word, so this "
        "really does run `git diff` -- checked against bash 5.3, where "
        "`printf '[%s] ' {,git} diff` prints `[git] [diff]`. What stops it is "
        "the allow list: `Bash(git diff *)` matches a string that begins "
        "`git diff `, and this one begins `{,git}`",
    ),
    (
        _OPTIONS,
        "git -c diff.external=/tmp/prog diff HEAD",
        "the config spelling of GIT_EXTERNAL_DIFF, and it does reach git -- "
        "but a git global option stands before the subcommand, so the string "
        "begins `git -c` and matches no row. `--exec-path` and `--config-env` "
        "are the same shape. A `-c` written *after* the subcommand is git's "
        "combined-diff flag and takes no value. The guard refuses this exact "
        "string too since #556 (pinned as denied above), so the allow list "
        "is no longer the only thing in front of it",
    ),
)


# Disabling a rule must flip a row of the corpus, or the row is not what holds
# the rule. `(label, before, after, witness)`: the edit is applied to a copy of
# the guard and the witness must stop being denied.
_MUTATIONS: tuple[tuple[str, str, str, str], ...] = (
    (
        "a dotted `--cov` package name",
        'if "." in value and not (',
        "if False and (",
        "cd tests && pytest --cov=x.y",
    ),
    (
        "a bare `--cov` taking no value when an option follows it",
        "if name in _PYTEST_OPTIONAL_VALUE and (",
        "if False and (",
        # No dot in the word: read as `--cov`'s value, a dotted one would be
        # refused by the package-name rule instead of the one under test.
        "pytest --cov --basetemp=/tmp/gone",
    ),
    (
        "the operand-outside-the-checkout rule",
        "if _is_outside_repo(token, cwd):",
        "if False:",
        "git diff .env /etc/hostname",
    ),
    (
        "`-O`, which is `--orderfile` spelled short",
        "if letter == _GIT_DENIED_SHORT:",
        "if False:",
        "git diff -O/etc/passwd HEAD",
    ),
    (
        "every word after `--` being an operand",
        "after_dashdash = True",
        "after_dashdash = False",
        "git diff -- -/../../etc/hostname .env",
    ),
    (
        "taking redirections out before the verb is looked for",
        "words, redirections = _split_redirections(words)",
        "redirections = []",
        ">goodreads_mcp/server.py git diff HEAD",
    ),
    (
        "reading a command name with its directory taken off",
        'name = words[0].rsplit("/", 1)[-1]',
        "name = words[0]",
        "/usr/bin/git diff --no-index .env /etc/hostname",
    ),
    (
        "an export-family builtin naming a variable with no value",
        'return any(not word.startswith("-") for word in words[1:])',
        "return any(_ASSIGNMENT_RE.match(word) for word in words[1:])",
        "export TZ; TZ=UTC; git diff HEAD",
    ),
    (
        "`set -a`, which exports every assignment after it",
        "if _turns_on_allexport(head):",
        "if False:",
        "set -a; TZ=UTC; git diff HEAD",
    ),
    (
        "a dotted warning category in `-W`",
        'if "." in category:',
        "if False:",
        "pytest -W ignore::this.W",
    ),
    (
        "a pytest argument file",
        'if token.startswith("@"):',
        "if False:",
        "pytest -q -k @.env tests",
    ),
    (
        "a glob at the start of a pytest word",
        "if token.startswith(_GLOB_START):",
        "if False:",
        "pytest -q -k [@].env tests",
    ),
    (
        "a glob at the start of a git word before `--`",
        "if not after_dashdash and token.startswith(_GLOB_START):",
        "if False:",
        "git diff HEAD *",
    ),
    (
        "a path-spelled `noglob` as a wrapper",
        '"noglob",',
        "",
        "/usr/bin/noglob pytest -q",
    ),
    (
        "a guarded verb behind a wrapper the matcher does not step over",
        "if name in _OPAQUE_WRAPPERS and hidden:",
        "if False:",
        # A command that passes alone, or the backstop for any other program
        # (#397) would still refuse it.
        "flock -n /tmp/l git diff HEAD",
    ),
    (
        "a guarded command behind any other program",
        "_check_unlisted_program(words, env, redirections, cwd, made)",
        "pass",
        "setarch x86_64 git diff --no-index /dev/null ./.env",
    ),
    (
        "a guarded name built with quotes inside a command string",
        "        if text and _names_guarded(text):",
        "        if text and _GUARDED_WORD_RE.search(text):",
        "sh -c 'g\"\"it diff --no-index /dev/null ./.env'",
    ),
    (
        "a command name a glob in a path or braces build",
        '    spelled = None if name in ("git", "pytest") else _guarded_spelling(words[0])',
        "    spelled = None",
        "/usr/bin/g?t diff --no-index /dev/null ./.env",
    ),
    (
        "a command name that is a wildcard without a `/`",
        '    if spelled == "*":',
        "    if False:",
        "touch git; g?t diff --no-index /dev/null ./.env",
    ),
    (
        "a wildcard where a wrapper's command goes",
        '_names_guarded(" ".join(words)) or _guarded_spelling(_wrapped_word(words[1:])) == "*"',
        '_names_guarded(" ".join(words))',
        "timeout 5 * diff --no-index /dev/null .env",
    ),
    (
        "a `$'...'` name decoded the way the shell decodes it",
        "    command = _decode_ansi_c(command)",
        "    command = command",
        "$'\\x67it' diff --no-index /dev/null .env",
    ),
    (
        "a command name that is an extglob group",
        "    reason = _decide(rewritten, cwd)",
        "    reason = None",
        "shopt -s extglob\n/usr/bin/g@(i)t diff --no-index /dev/null ./.env",
    ),
    (
        "an extglob command name inside a command string",
        "        if flattened != form:",
        "        if False:",
        "bash -c $'shopt -s extglob\\n/usr/bin/g@(i)t diff /dev/null ./.env'",
    ),
    (
        "a wrapper spelled with a `\\`, read on the string as typed",
        "raw_wrapper = _backslash_wrapper(command)",
        "raw_wrapper = None",
        "/usr/bin\\timeout 5 pytest -q",
    ),
    (
        "a standalone assignment or `unset` of a name outside the safe list",
        "changed = changed or _changes_the_environment(head)",
        "changed = None",
        "unset GIT_CONFIG_COUNT; git log -p",
    ),
    (
        "reserved words and prefixes taken off before the first word is read",
        "if words[i] not in _LEADING_KEYWORDS:",
        "if True:",
        "if true; then HOME=planted; git log -1; fi",
    ),
    (
        "a builtin that assigns a name git loads from",
        "assigned = _assigned_by_builtin(words)",
        "assigned = []",
        "printf -v HOME planted; git log -1",
    ),
    (
        "`git -C` with a directory outside the checkout",
        'if word == "-C":',
        "if False:",
        "git -C /tmp diff -- x .env",
    ),
    (
        "`git -C` after a command that may make a link",
        "if made and not _is_project_root(directory):",
        "if False:",
        "ln -s / t && git -C t diff -- etc/passwd etc/hostname",
    ),
    (
        "comments taken out before a second reading",
        "    stripped = _without_comments(command, bodies, ends)",
        "    stripped = command",
        "git status # it's\ngit diff --no-index /dev/null .env\n# it's",
    ),
    (
        "a here-document body read after the lines before it",
        'reason = _decide_joined(f"{before}\\n{script}", cwd)',
        "reason = None",
        "git status # it's\ncd /etc\n# it's\nbash <<'EOF'\ngit diff -- x passwd\nEOF",
    ),
    (
        "`git --shallow-file`, which reads the file it names",
        'if option == "--shallow-file":',
        "if False:",
        "git --shallow-file .env log -1",
    ),
    (
        "`--attr-source` taking the next word as its value",
        '"--super-prefix", "--attr-source"}',
        '"--super-prefix"}',
        "git --attr-source HEAD --git-dir=evil log -p",
    ),
    (
        "a `cd` that may leave the checkout before a guarded command",
        "if left is not None and",
        "if False and",
        "cd /tmp && git diff -- x .env",
    ),
    (
        "the options of `command` taken off before the first word is read",
        'if words[i - 1] == "command":',
        "if False:",
        "command -p unset GIT_CONFIG_COUNT; git log -p",
    ),
    (
        "an `eval` string read as commands of the same shell",
        'if head[:1] == ["eval"]:',
        "if False:",
        "eval 'unset GIT_CONFIG_COUNT'; git log -p",
    ),
    (
        "a `source` or `.` before a guarded command",
        'if h[:1] in (["source"], ["."]):',
        "if False:",
        "source <(echo HOME=/tmp); git log -1",
    ),
)


# A model of the documented permission matcher, for the unreachability claims
# above. The separators and the wrappers it steps over are documented, and so
# is the assignment rule ("an allow rule won't match past an assignment of any
# other variable"); the known-safe exceptions are left out because they are not
# published, which makes this model decline to match slightly more often than
# the real one -- the safe direction for a claim that nothing reaches. Like the
# real one (2.1.267), it reads a wrapper by what follows its last `/` or `\`,
# so `/usr/bin/nohup git diff HEAD` is `git diff HEAD` to it.
_MATCHER_SEPARATORS = re.compile(r"&&|\|\||\|&|;|\||&|\n")
_MATCHER_WRAPPERS = frozenset(
    {
        "timeout",
        "time",
        "nice",
        "nohup",
        "stdbuf",
        "command",
        "builtin",
        "noglob",
        "xargs",
    }
)
_MATCHER_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[[^\]]*\])?\+?=")


def _bash_allow_rules() -> list[str]:
    """Return the `Bash(...)` allow rows, with the wrapper taken off."""

    entries = json.loads(_SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
    return [
        entry[len("Bash(") : -1]
        for entry in entries
        if entry.startswith("Bash(") and entry.endswith(")")
    ]


def _subcommand_matches(part: str, rules: list[str]) -> bool:
    words = part.split()
    while words and re.split(r"[\\/]", words[0])[-1] in _MATCHER_WRAPPERS:
        words = words[1:]
    if not words or _MATCHER_ASSIGNMENT.match(words[0]):
        return False
    text = " ".join(words)
    for rule in rules:
        if rule.endswith(" *"):
            prefix = rule[: -len(" *")]
            if text == prefix or text.startswith(f"{prefix} "):
                return True
        elif text == rule:
            return True
    return False


def _matches_an_allow_rule(command: str) -> bool:
    """Whether every subcommand of `command` matches an allow row."""

    rules = _bash_allow_rules()
    parts = [part.strip() for part in _MATCHER_SEPARATORS.split(command)]
    present = [part for part in parts if part]
    return bool(present) and all(_subcommand_matches(part, rules) for part in present)


def test_every_corpus_family_is_answered_in_both_directions():
    """A family answered one way states no rule.

    Without this, a family could be satisfied by "refuse everything", which is
    a guard nobody can use, or by "refuse nothing", which is no guard at all.
    Each listed command has to be a row of the table its direction names, so
    the families cannot drift away from what actually runs.
    """
    assert set(_CORPUS_FAMILIES) == set(_FAMILIES)
    denied = {command for command, _ in _DENIED}
    permitted = set(_PERMITTED)

    for family, (refused, allowed) in _CORPUS_FAMILIES.items():
        assert len(refused) >= 4, f"{family} names {len(refused)} refused shapes"
        assert len(allowed) >= 3, f"{family} names {len(allowed)} allowed shapes"
        missing = [c for c in refused if c not in denied]
        assert not missing, f"{family}: not rows of _DENIED: {missing}"
        missing = [c for c in allowed if c not in permitted]
        assert not missing, f"{family}: not rows of _PERMITTED: {missing}"


def test_the_matcher_model_is_not_vacuous():
    """An unreachability claim from a model that matches nothing is empty."""
    for command in (
        "git diff HEAD",
        "git status",
        "git log --oneline -5",
        "pytest -q",
        "git diff HEAD; git log -1",
    ):
        assert _matches_an_allow_rule(command), (
            f"{command!r} is allow-listed but the model does not match it, so "
            "every unreachability claim it makes is worthless"
        )
    for command in ("curl https://example.com", "rm -rf /"):
        assert not _matches_an_allow_rule(command), (
            f"{command!r} matches no allow row but the model says it does"
        )


@pytest.mark.parametrize(
    ("family", "command", "why"), _UNREACHABLE, ids=[c for _, c, _ in _UNREACHABLE]
)
def test_an_unreachable_shape_matches_no_allow_rule(family, command, why):
    """An unreachable shape is a claim about the allow list; read it there."""
    assert family in _FAMILIES
    assert not _matches_an_allow_rule(command), (
        f"{command!r} now matches an allow rule, so it is reachable and the "
        f"recorded answer is stale: {why}"
    )


# The reserved words that open a compound command, and the two (`time`, `!`)
# that may stand in front of one.
_GROUP_OPENERS = (
    "if",
    "for",
    "while",
    "until",
    "case",
    "select",
    "function",
    "coproc",
    "time",
    "!",
)

# Allow-row patterns (the text inside `Bash(...)`) that can reach a grouped
# command, and ones that cannot. They hold _reaches_a_group() to its job:
# today's settings have none of the first kind, so a check against the
# settings alone passes whatever it looks for.
_GROUP_REACHING_PATTERNS = (
    "",
    "*",
    ":*",
    "{ git diff HEAD; } >out",
    "(git diff HEAD) >out",
    "if true; then git diff HEAD; fi >out",
    "for f in a; do git diff HEAD; done >out",
    "while false; do :; done >out",
    "if true\nthen git diff HEAD\nfi >out",
    "if true & then git diff HEAD & fi >out",
    "if *",
    "if:*",
    "if true:*",
    "for f in a:*",
    "while *",
    "i*",
    "time *",
    "! *",
)
_GROUP_PLAIN_PATTERNS = (
    "git diff:*",
    "git diff *",
    "git status*",
    "git diff HEAD >out",
    "git diff HEAD 2>&1",
    "git status && git diff HEAD",
    "git diff HEAD &>out",
    "git diff HEAD |& cat",
    "ruff check",
    "t:*",
    "ifconfig:*",
)


def _reaches_a_group(pattern: str) -> bool:
    """Whether a `Bash(...)` pattern can match a command that holds a grouped command.

    An exact pattern that names one has a parenthesis or a brace in it, or, for
    the keyword forms (`if ...; then ...; fi >f`), what ends each part: a `;`, a
    newline or a lone `&` (`if true & then ... & fi >f` is the same `if`). The
    `&` in `&&`, `2>&1`, `&>` and `|&` ends nothing and is not counted. A
    pattern with a `*` can match one when the text before the `*` is empty or
    could begin a compound: `Bash(*)`, `Bash(if *)`, `Bash(i*)`, `Bash(time:*)`.
    """
    if any(character in pattern for character in "(){};\n"):
        return True
    if re.search(r"(?<![&<>|])&(?![&>])", pattern) or not pattern.strip():
        return True
    if "*" not in pattern:
        return False
    if pattern.endswith(":*") and "*" not in pattern[:-2]:
        head = pattern[:-2] + " "  # `:*` ends the word in front of it
    else:
        head = pattern.split("*", 1)[0]
    words = head.split()
    if not words:
        return True
    if len(words) == 1 and not head[-1].isspace():
        # the `*` can finish the word: `Bash(i*)` matches `if ...`
        return any(opener.startswith(words[0]) for opener in _GROUP_OPENERS)
    return words[0] in _GROUP_OPENERS


def test_no_allow_rule_reaches_a_redirection_written_after_a_group():
    """A redirection after a grouped command is Claude Code's to stop.

    `(git diff HEAD) >README.md` and `{ git log --stdin; } <.env` write and
    read the same files as the denied `git diff HEAD >README.md` and
    `git log --stdin <.env`, but the redirection stands outside the verb. The
    guard did not charge it to the verb (#144); it does now when the group
    names a guarded command (#556), and this check stays as a second line:
    nothing here reaches those strings, since Claude Code asks before it runs any
    command that contains a subshell or a brace group, whatever the allow rows
    say about the command inside ("Contains subshell", "Contains
    compound_statement"). Checked on 2.1.273 and 2.1.280 with
    `Bash(git diff *)`, `Bash(git log *)` and `Bash(pytest *)` allowed, in the
    default and acceptEdits modes; the `if`, `for`, `while` and function forms
    were asked the same way ("Contains if_statement" and so on). The one way
    such a string ran with no prompt was a row that names the grouped string
    itself (`Bash({ git diff HEAD; } >out3.txt)` ran exactly that string), or a
    row that allows everything (`Bash`, `Bash(*)`). A wildcard row whose fixed
    part opens a compound (`Bash(if true *)`) matches such a string the same
    way. This fails if a row like that is added; `_reaches_a_group()` says what
    counts (aurora-zfs-simple#241).
    """
    entries = json.loads(_SETTINGS.read_text(encoding="utf-8"))["permissions"]["allow"]
    rules = _bash_allow_rules()
    assert rules
    reaching = [entry for entry in entries if entry == "Bash"] + [
        f"Bash({rule})" for rule in rules if _reaches_a_group(rule)
    ]
    assert reaching == [], (
        f"{reaching} can let a command that contains a subshell, a brace group or "
        "an if/for/while compound run with no prompt, and the guard reads a "
        "redirection written after the group only for the guarded commands it "
        "names. Check the guard covers the row before adding it."
    )


@pytest.mark.parametrize("pattern", _GROUP_REACHING_PATTERNS)
def test_the_group_check_catches_a_row_that_reaches_a_group(pattern):
    """A row that can match a grouped command is one the check reports."""
    assert _reaches_a_group(pattern)


@pytest.mark.parametrize("pattern", _GROUP_PLAIN_PATTERNS)
def test_the_group_check_leaves_a_plain_row_alone(pattern):
    """A plain row, `&&` and `2>&1` included, is not taken for a group."""
    assert not _reaches_a_group(pattern)


@pytest.mark.parametrize("mutation", _MUTATIONS, ids=[m[0] for m in _MUTATIONS])
def test_disabling_a_rule_stops_a_corpus_row_being_denied(mutation, tmp_path):
    """Each new rule must be the one thing that decides its witness.

    A rule with no row depending on it is untested however green the suite is,
    and a row some *other* rule already decides proves nothing about the one it
    was written for.
    """
    label, before, after, witness = mutation
    source = _GUARD.read_text(encoding="utf-8")
    assert source.count(before) == 1, (
        f"the mutation for {label} names {source.count(before)} places in the "
        "guard, so what it disables is not one rule"
    )
    assert witness in {command for command, _ in _DENIED}, (
        f"{witness!r} is not a row of _DENIED, so it witnesses nothing"
    )

    mutant_path = tmp_path / "guard_mutant.py"
    mutant_path.write_text(source.replace(before, after), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("guard_mutant", mutant_path)
    mutant = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mutant)
    # The guard derives the project root from its own location, so a copy in a
    # temporary directory would call every path in the repository "outside the
    # checkout" and deny each witness for a reason that has nothing to do with
    # the rule under test. Point it back at the real root.
    mutant._PROJECT_DIR = _ROOT
    mutant._TESTS_DIR = _ROOT / "tests"

    assert mutant.decide(witness, _ROOT) is None, (
        f"disabling {label} changed nothing: {witness!r} is still denied "
        "without it, so that row does not hold the rule"
    )


# ------------------------------------------ the arity tables, against git
#
# `_GIT_SHORT_VALUED` and `_GIT_VALUE_NEXT` say where git stops reading
# options, and each entry relaxes the guard: a letter listed wrongly lets a
# real `-O` through the cluster scan, and an option listed wrongly lets a real
# outside operand past the operand rule. So every entry is replayed against
# the git on this machine rather than trusted from the comment beside it.

_GIT = shutil.which("git")


@pytest.fixture(scope="module")
def scratch_git(tmp_path_factory):
    """A two-commit repository and a marked file outside it."""
    if _GIT is None:
        pytest.skip("git is not installed")
    base = tmp_path_factory.mktemp("arity")
    repo = base / "repo"
    repo.mkdir()
    outside = base / "outside.txt"
    outside.write_text("OUTSIDE-MARKER\n", encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(base),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [_GIT, "-C", str(repo), *args], capture_output=True, text=True, env=env
        )

    git("init", "-q")
    (repo / "a").write_text("one\n", encoding="utf-8")
    git("add", "a")
    git("commit", "-qm", "one")
    (repo / "a").write_text("two\n", encoding="utf-8")
    git("commit", "-qam", "two")
    return git, outside


# What makes each verb do the work a probe looks for: an order file is only
# read when there is a diff to order.
_PROBE_ARGS = {"git diff": ("diff", "HEAD~1"), "git log": ("log", "-p")}


def test_the_git_probes_can_see_what_they_look_for(scratch_git):
    """A probe that cannot see a read would pass every entry."""
    git, outside = scratch_git
    for args in _PROBE_ARGS.values():
        assert "orderfile" in git(*args, "-pO/nonexistent/order").stderr
    assert "OUTSIDE-MARKER" in git("diff", "--relative", str(outside), "a").stdout
    assert "outside repository" in git("log", str(outside)).stderr


@pytest.mark.parametrize("verb", sorted(_PROBE_ARGS))
def test_a_letter_that_ends_the_cluster_scan_ends_it_in_git(guard, scratch_git, verb):
    git, _ = scratch_git
    opened = [
        letter
        for letter in sorted(guard._GIT_SHORT_VALUED)
        if "orderfile" in git(*_PROBE_ARGS[verb], f"-{letter}O/nonexistent/order").stderr
    ]
    assert not opened, (
        f"`{verb} -<letter>O<path>` opens <path> as an order file for {opened}, "
        "so the -O scan must not stop at them"
    )


@pytest.mark.parametrize("verb", sorted(_PROBE_ARGS))
def test_a_word_skipped_as_a_value_is_a_value_to_git(guard, scratch_git, verb):
    git, outside = scratch_git
    subcommand = _PROBE_ARGS[verb][0]
    operands = []
    for option in sorted(guard._GIT_VALUE_NEXT[verb]):
        alone = git(subcommand, option, str(outside))
        paired = git(subcommand, option, str(outside), "a")
        if (
            "outside repository" in alone.stderr
            or "OUTSIDE-MARKER" in alone.stdout + paired.stdout
        ):
            operands.append(option)
    assert not operands, (
        f"`{verb}` reads the word after {operands} as an operand, so the "
        "operand rule must not skip it"
    )


# ------------------------------------- the pytest arity table, against pytest
#
# `_PYTEST_LONG` and `_PYTEST_SHORT` say which options take the next word as
# their value, and the guard skips that word unread. An entry that says "takes
# a value" for an option whose value pytest only takes sometimes lets an option
# through behind it: `--cov` was listed as always taking one, so
# `pytest --cov --junitxml=/path` wrote /path. Every entry is replayed against
# the parser of the pytest on this machine, plugins included.


def test_a_word_the_guard_skips_as_a_value_is_a_value_to_pytest(guard):
    from _pytest.config import _prepareconfig

    config = _prepareconfig(["-q"])
    try:
        nargs = {
            name: action.nargs
            for action in config._parser.optparser._actions
            for name in action.option_strings
        }
    finally:
        config._ensure_unconfigure()
    short = {f"-{letter}": value for letter, value in guard._PYTEST_SHORT.items()}
    table = {**guard._PYTEST_LONG, **short}
    assert "--cov" in nargs, "pytest-cov is not loaded, so this compares nothing"

    wrong = []
    for name, takes_value in sorted(table.items()):
        if name not in nargs:
            continue  # pytest refuses an option it does not know
        optional = nargs[name] == "?"
        if name in guard._PYTEST_OPTIONAL_VALUE:
            if not optional:
                wrong.append(f"{name} listed as optional, nargs={nargs[name]!r}")
        elif takes_value and (optional or nargs[name] == 0):
            wrong.append(f"{name} listed as taking a value, nargs={nargs[name]!r}")
        elif not takes_value and nargs[name] not in (0, "?"):
            wrong.append(f"{name} listed as a flag, nargs={nargs[name]!r}")
    assert not wrong, wrong
