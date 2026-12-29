## 2026-12-28 - nightly read timeout on the similar-books page (#574)

**Done (PR open):** a GET that hits a read timeout is retried once
(`GoodreadsClient._request`).

**In flight:** that PR.

**Blocked on:** nothing.

**Watch:** #574 is proven only by later nightly runs. The stall has lasted
through two attempts 60s apart before, so one retry may not always be enough.
