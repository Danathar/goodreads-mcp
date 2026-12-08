## What

<!-- What does this change do, and why? -->

## Checks

- [ ] `pytest -q` passes locally
- [ ] `python scripts/check_branch_coverage.py coverage.json` passes (after `pytest -q --cov=goodreads_mcp --cov-report=json`)
  (a Claude session cannot write the JSON report, because the Bash guard refuses it: leave this unticked and rely on CI)
- [ ] `npx -y @anthropic-ai/mcpb@2.1.2 validate ./manifest.json` passes (if `manifest.json` changed)
- [ ] Version in `pyproject.toml` / `manifest.json` left unchanged (only the pull request from the release workflow's `prepare` branch changes it)
