# 4. One trace per turn

2026-12-24. Accepted.

One trace per session is simple, but a long session can pass the backend's trace
size limit, and the rest is then discarded.

**Decision:** each turn is a trace, and turns are joined by
`gen_ai.conversation.id`. Claude Code and OpenCode do this in their own telemetry.

**Cost:** viewing a whole session needs a query by conversation, not one trace id.
