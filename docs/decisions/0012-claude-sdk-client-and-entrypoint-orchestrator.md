# 12. Report Claude Agent SDK runs as sdk and use a T3 Code entrypoint as an orchestrator sign

2026-12-31. Accepted. Supersedes the exact-signs list in
[decision 11](0011-orchestrator-field-and-label.md).

When T3 Code runs Claude Code through the Claude Agent SDK, Claude writes
`entrypoint: "t3-code"` in its transcript. Copying that straight into `client` repeats
`orchestrator` (`t3code`) and splits SDK runs across several `client` names (`t3-code`,
`sdk-ts`, `sdk-py`, `sdk-cli`). On the other hand, turning `t3-code` into `sdk` alone would
throw away an exact sign that T3 Code ran the session when stintd was not running, T3 Code's
database could not be read, or history is replayed from transcripts.

**Decision:**

- Map Claude Code's Agent SDK `entrypoint` values (`t3-code`, `sdk-ts`, `sdk-py`, `sdk-cli`)
  to one `client` value, `sdk`, via a small explicit table. Only programs that drive Claude
  through the Agent SDK belong in that table; a program that runs the plain `claude` CLI
  (such as herdr) writes `cli` and needs no entry. Other valid entrypoints (`cli`,
  `claude-desktop`, etc.) pass through unchanged, invalid ones stay `null`, and Cowork's
  path-fixed `cowork` client is unchanged.
- Extend the exact signs in [decision 11](0011-orchestrator-field-and-label.md): a T3-written
  `entrypoint` (`t3-code`) in a Claude transcript is also an exact sign of `t3code`, alongside
  T3 Code's native session id and herdr's process and environment. Folder names are still
  never used.
- The parser leaves `event.orchestrator` as `null` and keeps the orchestrator hint (`t3code`)
  on the parsed transcript. The store and history report code use that hint only when no saved
  or live origin exists for the session; live T3 Code and herdr detection still win.
- Events saved before this change keep their recorded `client` (`t3-code`, `sdk-ts`, etc.) and
  running totals; new SDK events start a `client="sdk"` series from zero
  ([decision 6](0006-metrics-are-running-totals.md)).

**Cost:** new orchestrators that drive Claude through the Agent SDK and write their own
`entrypoint` must be added to the explicit table. Old saved events and metric series keep
`t3-code` or `sdk-ts`, while new events count under `sdk`.
