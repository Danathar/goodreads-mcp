"""Join the refusal classes of the gate corpus to `docs/SECURITY-AI.md`.

Every `refuse` row of `tests/fixtures/gate-refusal-corpus.json` carries a
`class`. A corpus sync can add a class, and the guard can learn to refuse it,
while the page that explains the guard to a person says nothing about it
(#496). `test_security_ai_doc.py` ties the page to the guard's constructs and
options, not to these classes.

Each class that this repository's allow rules reach needs its own entry in one
list on the page, and that entry must carry the words declared for it below. A
word elsewhere on the page does not count: "comment", "wrapper" and
"redirection" all appear in other sections for other reasons. A word is not
proof that an entry is right. It stops the page going silent, and a reviewer
still reads the sentence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from test_gate_refusal_corpus import allow_prefixes, applies

_ROOT = Path(__file__).resolve().parent.parent
_CORPUS = _ROOT / "tests" / "fixtures" / "gate-refusal-corpus.json"
_DOC = _ROOT / "docs" / "SECURITY-AI.md"
_SETTINGS = _ROOT / ".claude" / "settings.json"

_HEADING = "### What the guard refuses, class by class"
_ENTRY_RE = re.compile(r"^- \*\*([^*\n]+)\*\*:(.*(?:\n  .*)*)", re.M)

# Per class, the words its entry must carry (any letter case, line wraps
# ignored). A class new to the corpus has no row here and fails until someone
# writes down what the page says about it.
CLASS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "comment": ("comment", "apostrophe"),
    "compound command": ("compound",),
    "configuration override": ("safe.bareRepository", "--config-env"),
    "configuration reach": ("XDG_CONFIG_HOME", "printf -v", "mapfile", "arithmetic", "getopts"),
    "configuration removal": (
        "unset",
        "export -n",
        "+x",
        "env -u",
        "env -i",
        "--ignore-environment",
        "exec -c",
        "GIT_CONFIG",
    ),
    "directory change": ("pushd", "env -C", "git -C"),
    "environment": ("GIT_EXTERNAL_DIFF",),
    "here-document": ("here-document", "<<'EOF'"),
    "name spelling": ("extglob", "brace", "glob"),
    "named repository": ("--git-dir", "--work-tree", "--bare"),
    "option that reads a file": ("--shallow-file",),
    "plain-file read": ("plain file", "--no-index"),
    "redirection": ("redirection",),
    "shell expansion": ("brace", "substitution", "`~`"),
    "shell standard input": ("standard input", "printf 'git log", "here-string", "bash <<'EOF'"),
    "unlisted program": ("setarch",),
    "wrapper": ("wrapper", "flock", "xargs"),
    "write through git": ("--output=",),
}


def refusal_classes(rows: list[dict], prefixes: list[str]) -> list[str]:
    """The classes of the `refuse` rows the allow rules reach, sorted."""
    return sorted({r["class"] for r in rows if r["verdict"] == "refuse" and applies(r, prefixes)})


def entries(page: str) -> dict[str, str]:
    """Class name -> entry text, from the list under `_HEADING`."""
    _, found, rest = page.partition(f"\n{_HEADING}\n")
    if not found:
        return {}
    section = re.split(r"^#{2,3} ", rest, maxsplit=1, flags=re.M)[0]
    return {name: " ".join(text.split()) for name, text in _ENTRY_RE.findall(section)}


def undocumented(classes: list[str], page: str, keywords: dict[str, tuple[str, ...]]) -> list[str]:
    """One message per class the page does not explain, naming the class."""
    listed = entries(page)
    problems = []
    for name in classes:
        if name not in keywords:
            problems.append(f"{name!r}: no words declared in CLASS_KEYWORDS")
        if name not in listed:
            problems.append(f"{name!r}: docs/SECURITY-AI.md has no entry for it")
            continue
        text = listed[name].lower()
        missing = [word for word in keywords.get(name, ()) if word.lower() not in text]
        if missing:
            problems.append(f"{name!r}: its entry in docs/SECURITY-AI.md does not mention {missing}")
    return problems


def _live_classes() -> list[str]:
    rows = json.loads(_CORPUS.read_text(encoding="utf-8"))["rows"]
    settings = json.loads(_SETTINGS.read_text(encoding="utf-8"))
    return refusal_classes(rows, allow_prefixes(settings))


def test_every_refusal_class_reached_here_is_explained_on_the_page():
    page = _DOC.read_text(encoding="utf-8")
    assert undocumented(_live_classes(), page, CLASS_KEYWORDS) == []


def test_the_table_and_the_page_list_no_class_the_corpus_has_dropped():
    classes = _live_classes()
    assert sorted(CLASS_KEYWORDS) == classes
    assert sorted(entries(_DOC.read_text(encoding="utf-8"))) == classes


# ----------------------------------------------- the check fails when it should

_PAGE = f"""# Page

A wrapper, and exec -c, mentioned outside the list.

{_HEADING}

- **wrapper**: a wrapper is refused.
- **configuration removal**: env -i and
  exec -c are refused.

## Next
"""
_WORDS = {"wrapper": ("wrapper",), "configuration removal": ("env -i", "exec -c")}
_BOTH = ["configuration removal", "wrapper"]


def test_a_page_with_every_entry_and_word_passes():
    assert undocumented(_BOTH, _PAGE, _WORDS) == []


def test_a_class_with_no_entry_is_named():
    page = _PAGE.replace("- **wrapper**: a wrapper is refused.\n", "")
    (problem,) = undocumented(_BOTH, page, _WORDS)
    assert "'wrapper'" in problem and "no entry" in problem


def test_a_word_outside_the_entry_does_not_count():
    page = _PAGE.replace("  exec -c are refused.", "  others are refused.")
    (problem,) = undocumented(_BOTH, page, _WORDS)
    assert "'configuration removal'" in problem and "exec -c" in problem


def test_a_class_with_no_declared_words_is_named():
    (problem,) = undocumented(_BOTH, _PAGE, {"wrapper": ("wrapper",)})
    assert "'configuration removal'" in problem and "no words declared" in problem


def test_a_page_without_the_list_explains_nothing():
    assert len(undocumented(_BOTH, "A wrapper, env -i, exec -c.\n", _WORDS)) == len(_BOTH)


def test_only_refused_rows_the_allow_rules_reach_need_an_entry():
    rows = [
        {"class": "wrapper", "verdict": "refuse", "requires": ["git diff"]},
        {"class": "push", "verdict": "refuse", "requires": ["git push"]},
        {"class": "ordinary use", "verdict": "allow", "requires": ["git diff"]},
    ]
    assert refusal_classes(rows, ["git diff"]) == ["wrapper"]
