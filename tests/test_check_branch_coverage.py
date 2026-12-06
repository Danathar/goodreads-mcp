"""Pin `scripts/check_branch_coverage.py`, the check for one-way decisions.

The script passes when every branch outcome is taken, so a version that read
nothing would pass every change too. Each verdict is driven here over a small
report held in memory, plus one real report of a throwaway module, so a change
in coverage's JSON layout shows up here and not as a silently green check.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "check_branch_coverage.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_branch_coverage", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cbc = _load()


def _report(files: dict, branch: bool = True) -> dict:
    return {"meta": {"branch_coverage": branch}, "files": files}


def _write(tmp_path: Path, report: dict) -> Path:
    path = tmp_path / "coverage.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_every_branch_taken_passes(tmp_path, capsys):
    path = _write(tmp_path, _report({"a.py": {"missing_branches": []}}))

    assert cbc.main([str(path)]) == 0
    assert "every branch outcome is taken" in capsys.readouterr().out


def test_an_untaken_branch_fails_and_is_named(tmp_path, capsys):
    report = _report(
        {
            "b.py": {"missing_branches": [[109, 111]]},
            "a.py": {"missing_branches": [[401, -396], [3, 5]]},
        }
    )

    assert cbc.main([str(_write(tmp_path, report))]) == 1
    out = capsys.readouterr().out
    assert out.index("a.py: 401->exit") < out.index("a.py: 3->5") < out.index("b.py: 109->111")


def test_a_report_without_branch_data_is_an_error_not_a_pass(tmp_path, capsys):
    path = _write(tmp_path, _report({"a.py": {}}, branch=False))

    assert cbc.main([str(path)]) == 2
    assert "--cov-branch" in capsys.readouterr().err


def test_a_missing_or_unreadable_report_is_an_error(tmp_path):
    assert cbc.main([str(tmp_path / "absent.json")]) == 2
    bad = tmp_path / "coverage.json"
    bad.write_text("not json", encoding="utf-8")
    assert cbc.main([str(bad)]) == 2


def test_the_default_report_path_is_coverage_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path, _report({"a.py": {"missing_branches": [[1, 2]]}}))

    assert cbc.main([]) == 1


def test_a_real_coverage_report_is_read(tmp_path):
    """coverage's own JSON for a module with one untaken outcome fails the check."""
    (tmp_path / "mod.py").write_text(
        "def f(x):\n    if x:\n        return 1\n    return 2\n", encoding="utf-8"
    )
    (tmp_path / "run.py").write_text("import mod\nmod.f(True)\n", encoding="utf-8")
    for args in (
        ["run", "--branch", "--include=mod.py", "run.py"],
        ["json", "-o", "coverage.json"],
    ):
        subprocess.run(
            [sys.executable, "-m", "coverage", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "coverage.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "mod.py: 2->4" in result.stdout
