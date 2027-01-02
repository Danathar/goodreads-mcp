"""Every GitHub Action the workflows call is pinned to a commit, and stays movable.

#260 found every `uses:` line naming a floating tag (`@v4`, `@release/v1`). A
tag can be moved by whoever controls the action's repository, and the next run
here would execute the new code with no diff in this repo. #264 pinned all of
them to the commit each tag pointed to, with the tag kept as a trailing
`# vN` comment, and #263 added bump proposals so the pins do not freeze. Those
came from Dependabot until #593 moved them to Renovate (`renovate.json`).

Nothing checked either half (#265). A new step written the usual way
(`uses: actions/cache@v4`) passed the suite, and so did a hand bump that moved
one copy of `actions/checkout` and left the other seven behind.

Lines are read as text, like the other workflow tests: the test extra ships no
YAML parser. Any line that says `uses:` must match the pinned shape exactly, so
a spelling this file does not know (quotes, `docker://`, a local `./` action)
fails rather than slipping past.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path

import _workflow_steps

_ROOT = Path(__file__).resolve().parents[1]
_RENOVATE = _ROOT / "renovate.json"

_USES = re.compile(r"^\s*(?:- )?uses:")
# Workflows that call no action on purpose, and why. Each one is listed by name
# so a workflow that merely lost its `uses:` lines still fails the scan below.
_NO_ACTIONS = {
    "agent-audit.yml": "reads pull requests with the runner's gh and jq; nothing is checked out, so no action runs",
    "agent-signature.yml": "reads the event's pull request body with the runner's jq; nothing is checked out, so no action runs",
    "auto-issues.yml": "one gh call on the runner's preinstalled CLI; nothing is checked out, so no action runs",
}

_PINNED = re.compile(
    r"^\s*(?:- )?uses: (?P<action>[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+)"
    r"@(?P<sha>[0-9a-f]{40}) # (?P<tag>v\d+(?:\.\d+){0,2})\s*$"
)


def _uses_lines() -> list[tuple[str, str]]:
    """(file:line, text) for every non-comment line that says `uses:`."""
    found = []
    for path in _workflow_steps.workflow_files():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _USES.match(line):
                found.append((f"{path.name}:{number}", line))
    return found


def test_the_scan_reaches_every_workflow_and_finds_the_known_actions():
    names = {path.name for path in _workflow_steps.workflow_files()}
    assert {"ci.yml", "release.yml", "nightly-compliance.yml", "ai-fix.yml", "labeler.yml"} <= names
    seen = {where.split(":")[0] for where, _ in _uses_lines()}
    unexpected = names - seen - set(_NO_ACTIONS)
    assert not unexpected, f"workflows with no uses: line at all: {sorted(unexpected)}"
    # The exemption must not outlive the workflow, or a rename would leave a
    # stale name here and the renamed file would silently be exempt too.
    assert set(_NO_ACTIONS) <= names, f"exempt workflows that no longer exist: {sorted(set(_NO_ACTIONS) - names)}"
    stale = sorted(set(_NO_ACTIONS) & seen)
    assert not stale, f"listed in _NO_ACTIONS but now calls an action: {stale}"
    actions = {m.group("action") for _, line in _uses_lines() if (m := _PINNED.match(line))}
    assert {"actions/checkout", "actions/setup-python", "pypa/gh-action-pypi-publish"} <= actions


def test_every_uses_line_is_pinned_to_a_full_commit_sha_with_its_tag_beside_it():
    bad = [f"{where}: {line.strip()}" for where, line in _uses_lines() if not _PINNED.match(line)]
    assert not bad, (
        "pin each action to the full 40-character commit and keep the tag as a"
        " trailing comment, e.g. `uses: actions/checkout@<sha> # v4`:\n" + "\n".join(bad)
    )


def test_each_action_is_pinned_to_one_commit_and_one_tag_everywhere():
    pins: dict[str, set[tuple[str, str]]] = defaultdict(set)
    where: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for location, line in _uses_lines():
        match = _PINNED.match(line)
        if match:
            key = (match.group("sha"), match.group("tag"))
            pins[match.group("action")].add(key)
            where[(match.group("action"), *key)].append(location)
    split = {
        action: {f"{sha[:12]} # {tag}": where[(action, sha, tag)] for sha, tag in keys}
        for action, keys in pins.items()
        if len(keys) > 1
    }
    assert not split, f"one action, two pins (a partial bump, or a SHA moved without its comment): {split}"


def test_one_commit_never_carries_two_tag_comments():
    tags: dict[str, set[str]] = defaultdict(set)
    for _, line in _uses_lines():
        match = _PINNED.match(line)
        if match:
            tags[match.group("sha")].add(match.group("tag"))
    assert not {sha: t for sha, t in tags.items() if len(t) > 1}


# Renovate's settings are read here as Renovate applies them: every matching
# packageRules entry in order, a later one overriding an earlier one. Only the
# keys and matchers listed below are understood. Anything else fails, because a
# key such as `ignoreDeps` or `matchPackageNames` could leave some actions out.
_TOP_KEYS = {"$schema", "extends", "forkProcessing", "enabledManagers", "semanticCommits", "packageRules"}
_MATCHERS = {"matchManagers": "manager", "matchUpdateTypes": "updateType", "matchDepTypes": "depType"}
_SETTINGS = {"description", "enabled", "groupName", "minimumReleaseAge", "labels", "semanticCommitType", "semanticCommitScope"}
_MIN_WAIT_DAYS = 3
# A called action and a called reusable workflow: both are `uses:` pins.
_ACTION_DEP_TYPES = ("action", "workflow")


def _renovate() -> dict:
    return json.loads(_RENOVATE.read_text(encoding="utf-8"))


def _effective(config: dict, **update: str) -> dict:
    """The settings Renovate ends up with for one github-actions update."""
    update["manager"] = "github-actions"
    result: dict = {}
    for rule in config["packageRules"]:
        matchers = {key for key in rule if key.startswith("match")}
        unknown = (matchers - _MATCHERS.keys()) | (rule.keys() - matchers - _SETTINGS)
        assert not unknown, f"renovate.json rule uses keys this test cannot judge: {sorted(unknown)}"
        if all(update[_MATCHERS[key]] in rule[key] for key in matchers):
            result.update({key: value for key, value in rule.items() if key in _SETTINGS})
    return result


def test_renovate_proposes_bumps_for_the_pinned_actions():
    assert _RENOVATE.is_file(), "without renovate.json the pins never move"
    config = _renovate()
    assert config.keys() <= _TOP_KEYS, f"keys this test cannot judge: {sorted(config.keys() - _TOP_KEYS)}"
    # Only presets Renovate ships, and none that this file has not looked at.
    assert config["extends"] == ["config:recommended", "schedule:weekly"]
    # Renovate skips a fork unless told otherwise, and this repository is one.
    assert config["forkProcessing"] == "enabled"
    assert config["enabledManagers"] == ["github-actions"]
    for dep_type in _ACTION_DEP_TYPES:
        for update_type in ("major", "minor", "patch", "digest"):
            settings = _effective(config, depType=dep_type, updateType=update_type)
            assert settings.get("enabled", True), f"{dep_type} {update_type} updates are off"


def test_two_bots_do_not_both_propose_action_bumps():
    assert not (_ROOT / ".github" / "dependabot.yml").exists()
    assert not (_ROOT / ".github" / "dependabot.yaml").exists()


def test_renovate_waits_before_taking_a_new_action_release():
    # A compromised action release is usually found and pulled within days.
    # Routine bumps merge soon after CI goes green, and release.yml and
    # ai-fix.yml hold `contents: write`, so a release has to age first.
    config = _renovate()
    for dep_type in _ACTION_DEP_TYPES:
        for update_type in ("major", "minor", "patch", "digest"):
            wait = _effective(config, depType=dep_type, updateType=update_type).get("minimumReleaseAge") or ""
            days = re.fullmatch(r"(\d+) days", wait)
            assert days and int(days.group(1)) >= _MIN_WAIT_DAYS, (
                f"{dep_type} {update_type} waits {wait!r}, under {_MIN_WAIT_DAYS} days"
            )


def test_only_routine_bumps_are_grouped_and_left_for_the_hive_to_merge():
    config = _renovate()
    for dep_type in _ACTION_DEP_TYPES:
        for update_type in ("minor", "patch"):
            settings = _effective(config, depType=dep_type, updateType=update_type)
            assert settings.get("groupName") == "GitHub Actions"
            assert settings.get("labels") == ["hive-review"]
        # A person decides on a major, and on a commit that moved under one tag.
        for update_type in ("major", "digest"):
            assert not _effective(config, depType=dep_type, updateType=update_type).get("labels")


def test_the_rule_reader_applies_matching_rules_in_order():
    config = {
        "packageRules": [
            {"matchUpdateTypes": ["major"], "labels": ["a"], "groupName": "g"},
            {"matchManagers": ["github-actions"], "labels": ["b"]},
            {"matchDepTypes": ["docker"], "enabled": False},
        ]
    }
    assert _effective(config, depType="action", updateType="major") == {"labels": ["b"], "groupName": "g"}
    assert _effective(config, depType="docker", updateType="patch") == {"labels": ["b"], "enabled": False}
