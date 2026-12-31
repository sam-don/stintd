# 13. Seen running in neither covers only what had started

2026-12-31. Accepted. Supersedes how long "seen running in neither" wins over the hint in
[decision 12](0012-claude-sdk-client-and-entrypoint-orchestrator.md).

A session that was seen running in neither orchestrator can be opened in T3 Code later. Its new
turns then have the `t3-code` entrypoint, but the earlier look still won over that hint for as long
as the service ran. The same turn was saved as `null`, or as `t3code` if the service had restarted
in between.

**Decision:**

- "Seen running in neither" wins over the hint only for turns and calls that had started when the
  session was last seen that way. Those that start later use their hint, unless a saved or live
  orchestrator covers the session. Everything else in decision 12 stays.
- The time of that look is kept in memory, not in the database.

**Cost:** a restart still forgets the look. A turn that T3 Code started before the look, and that is
saved after a restart when the session no longer runs, gets its hint instead of `null`. This needs
a restart between the look and the save, usually half a minute after the turn ends, and the hint is
itself an exact sign, so it is not worth a change of the database.
