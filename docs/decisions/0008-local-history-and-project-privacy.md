# 8. Keep history locally, and keep projects private

2026-12-27. Proposed.

Usage reports read every transcript each time, and agents delete old transcripts. People
want usage by project, but a path can hold a username, a customer, or an unannounced
product.

**Decision:**

- The local database keeps metadata only, in three tables: `turns`, `model_calls`, and
  `tool_calls`. Turns and model calls keep the full project path when the agent records
  it. These tables never keep titles, prompts, replies, or tool data. Rows stay until
  the user deletes the database.
- When upgrading, initialize `roots` from `files` first
  ([decision 7](0007-several-directories-and-one-identity.md)). Then clear `files` and
  read the transcripts again to fill the history. What was already counted or sent is
  not counted or sent again.
- The first saved version of an event is kept, and only an unknown project can be filled
  in later.
- Local reports read the database without writing to it. If the database is missing or
  behind, they also read the transcripts that are not saved yet, using the configured
  sources.
- Local reports show the cost saved when each call was collected, as exported metrics do
  ([decision 10](0010-cost-fixed-when-saved.md)). History filled in during an upgrade
  has no saved cost per call, so it uses the prices at that time, with dated changes.
- What is sent is a separate choice. `project-path` is `none` unless the user changes
  it. `folder` sends `stintd.project.name`, and `full` also sends `stintd.project.path`,
  on turn spans only. A project is never a metric label.
- A stricter choice also removes what is no longer allowed from traces waiting to be
  sent. A looser one adds nothing to them. Update identity and apply content and project
  privacy to waiting traces together, before sending.
- Check for changed settings before sending each request. If they changed, stop and
  reload before sending more.

This adds to [decision 3](0003-content-off-by-default.md) and
[decision 6](0006-metrics-are-running-totals.md) and replaces neither.

**Cost:** the database grows with use and holds a longer record of activity than the
agents keep, readable only by the user. Transcripts deleted before the upgrade cannot be
recovered. An older stintd cannot open the new database. One request already being sent
can still use the previous setting. Two projects with the same folder name look the same
in `folder` mode. Prompts and tool data can still contain paths when content is turned
on.
