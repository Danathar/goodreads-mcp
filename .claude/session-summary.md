# Session summary

A checkpoint an agent writes at the end of a working session and reads at the
start of the next one. Its job is narrow: carry forward the things that are
true right now and would otherwise have to be rediscovered.

Standing rules go in [AGENTS.md](../AGENTS.md). Things learned by getting them
wrong go in [memory/corrections.md](memory/corrections.md). This file is the
volatile layer — **overwrite it each session**, don't append.

## Format

```markdown
## <date> — <one-line focus>

**Done:** what landed, with PR/issue numbers
**In flight:** open PRs, unmerged branches, anything half-finished
**Blocked on:** decisions or merges needed before the next step
**Watch:** anything observed but not acted on
```

Keep it to what the next session needs. If something is durable, promote it to
AGENTS.md and leave it out of here.

---

## 2026-12-28 - nightly read timeout on the similar-books page (#574)

**Done (PR open):** a GET that hits a read timeout is retried once
(`GoodreadsClient._request`).

**In flight:** that PR.

**Blocked on:** nothing.

**Watch:** #574 is proven only by later nightly runs. The stall has lasted
through two attempts 60s apart before, so one retry may not always be enough.
