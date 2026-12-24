# 3. Content stays on the machine by default

2026-12-24. Accepted.

Prompts, replies, and tool results can hold passwords, keys, and private code. A
user may enter a shared or hosted backend without thinking about that.

**Decision:** a new install sends only activity data: agent, model, tokens, cost,
times, and tool names. Content has to be turned on, after the user is shown where it
will go.

**Cost:** traces say less until the user turns content on.
