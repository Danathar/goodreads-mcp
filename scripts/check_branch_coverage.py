"""Fail when a decision in goodreads_mcp/ is only ever tested one way.

The line-coverage gate counts lines no test runs. An `if` whose line runs but
whose other side no test ever takes still counts as covered, so a change can
add an untried path and keep coverage at 100%. This reads the JSON report
`pytest --cov=goodreads_mcp --cov-branch --cov-report=json` writes and fails
on any branch outcome no test takes.

A branch that cannot be taken on purpose is marked in the source with
`# pragma: no branch`, which coverage leaves out of the report, so the reason
sits next to the code instead of in a list here.

Exit codes: 0 every branch outcome is taken, 1 some are not (each is printed
as `file: FROM->TO`), 2 the report is missing or holds no branch data, so the
check cannot have run (dropping `--cov-branch` must not switch it off).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _arc(arc: list[int]) -> str:
    start, end = arc
    return f"{start}->{'exit' if end < 0 else end}"


def untaken_branches(report: dict) -> list[str]:
    """Every untaken branch outcome as `file: FROM->TO`, in file order.

    Raises ValueError when the report carries no branch data.
    """
    if not report.get("meta", {}).get("branch_coverage"):
        raise ValueError("the coverage report has no branch data (run with --cov-branch)")
    found = []
    for name, data in sorted(report.get("files", {}).items()):
        for arc in data.get("missing_branches", []):
            found.append(f"{name}: {_arc(arc)}")
    return found


def main(argv: list[str]) -> int:
    path = Path(argv[0] if argv else "coverage.json")
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        missing = untaken_branches(report)
    except (OSError, ValueError) as exc:
        print(f"check_branch_coverage: cannot check {path}: {exc}", file=sys.stderr)
        return 2
    if not missing:
        print("check_branch_coverage: every branch outcome is taken by a test")
        return 0
    print("check_branch_coverage: branch outcomes no test takes:")
    for line in missing:
        print(f"  {line}")
    print("Add a test that takes each one, or mark one that cannot be taken with `# pragma: no branch`.")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
