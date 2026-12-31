# 11. Record the orchestrator separately from agent and client

2026-12-31. Accepted.

herdr and T3 Code run other agents. Calling T3 Code an agent would hide that Claude Code did
the work, and calling it a client would replace what the agent itself says it ran in.

The new field is not called `harness`, because `agent` already holds the agent harness, such
as Claude Code, Grok Build, or Antigravity. herdr and T3 Code are a layer above that: they
start and arrange harnesses. That is what `orchestrator` means here.

**Decision:**

- Turns, model calls, and live sessions have an `orchestrator`: `herdr`, `t3code`, or `null`
  when it is not known. `agent` and `client` keep their meaning.
- It is sent as `stintd.orchestrator` on the spans of turns and model calls, and as the label
  `orchestrator` on all three metrics. Like `client`, it is left out when it is not known.
  `orchestrator` can no longer be the name of a resource attribute that the user sets.
- It comes only from exact signs: the native session id that T3 Code keeps, or the process and
  environment of a session in herdr. Folder names are never used.
- What runs each session is saved, because a turn is saved half a minute after it ends and its
  program may be gone by then. For herdr, only events since that process started count. A
  session that was in herdr is T3 Code's again only when a turn or a process began there after
  that, and only from then on. The orchestrator is forgotten when the session is seen running
  in neither.
- Like a cost ([decision 10](0010-cost-fixed-when-saved.md)), the orchestrator of an event is
  fixed when the event is saved. It is never filled in later, because that would move usage from one
  total to another.

**Totals:** a total belongs to its name and labels
([decision 6](0006-metrics-are-running-totals.md)), so an orchestrator makes a new series.

- An upgrade changes no saved total. Rows and series from before have no orchestrator, keep their
  value and start time, and go on counting sessions without a known orchestrator.
- A series with an orchestrator starts at zero, and is sent with that zero first. Nothing is
  subtracted from the old series, so no total ever goes down and nothing is counted twice.
- A sum over all series, such as `sum by (agent)`, continues without a gap. A query that
  names one exact series, without adding up, sees it stop growing when its sessions move to
  a series with an orchestrator.

**Cost:** there are up to three times as many series. Usage from before the upgrade stays
without an orchestrator, and so do herdr sessions that ran while stintd did not. An older
stintd cannot open the upgraded database.
