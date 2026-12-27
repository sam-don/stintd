# 7. Several directories per source, and one identity per machine

2026-12-27. Accepted.

People keep separate work and personal profiles, and install agents in unusual places.
Environment variables name only one directory, and a service may not see the ones set in
a shell. People also need to name a computer and tag what it sends. Changing that name
used to send the whole running total again under the new one.

**Decision:**

- Each source has an id and an ordered list of directories. `default` in the list means
  the built-in place, which environment variables can move. Including it adds to that
  place; leaving it out replaces it.
- Collecting, the live view, and `doctor` use the same list.
- A folder is read once, whatever its name. An event is recorded once per agent, type,
  and id, whichever directory it came from.
- The `roots` table records when each directory was first seen. Metrics from a directory
  count from then; older usage is sent as traces only. When upgrading, fill `roots` from
  the existing `files` table before clearing `files` to rebuild local history
  ([decision 8](0008-local-history-and-project-privacy.md)).
- Disabling a source stops reading it. What was saved or is waiting to be sent is kept.
- `host.name` and `service.instance.id` are the configured host name. Users can add
  other resource attributes, but cannot replace the ones stintd or its dashboards depend
  on.
- Waiting traces take the new identity when it changes.
- When the host name changes, each running total restarts with only the part that was
  not yet accepted. A known zero-cost series is kept
  ([decision 10](0010-cost-fixed-when-saved.md)). Changing other attributes does not
  restart the totals.
- Load and validate settings, credentials, sources, and prices as one snapshot, and
  apply it all together. If the configuration is broken at startup, exit with a non-zero
  status without reading or sending. If a reload fails while running, keep the last good
  configuration and report the problem. A change to prices only does not reset sending.

This adds to [decision 6](0006-metrics-are-running-totals.md) and does not replace it.

**Cost:** a stale copy of a session that is read first keeps its incomplete numbers.
Usage from while a source was disabled counts when it is enabled again. Changing the
host name back can hide some growth in the dashboards. A backend that turns resource
attributes into labels starts a new series, at the full total, when one changes. Two
computers with the same host name mix their totals. A broken configuration at startup
also stops the live view until it is fixed.
