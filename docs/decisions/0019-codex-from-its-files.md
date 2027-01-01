# 19. Read Codex from its files, and count it from them

2027-01-01. Accepted. Changes the default input of Codex in
[decision 16](0016-loopback-otlp-receiver.md).

Until now stintd knew Codex only from the log records it can send and from its hooks. Logs need a setting in
Codex and the receiver, and have no turns. Codex also saves each session in a file, a rollout, which has the
turns, tools, project, and tokens of every model call.

**Decision:**

- **The default input of Codex is `files`, not `logs`.** Someone who chose an input keeps it.
- **What was received before stays.** From the first received event until the update, `logs` stays the input,
  and the files count before and after that. So nothing counts twice. This is the rule of decision 16 for an
  agent that a package begins to read, now also for one that stintd itself begins to read.
- All of Codex is one agent, `codex`, with one source, because the CLI, the editor extension, the SDK, and
  T3 Code write to the same folder. `client` tells them apart.
- `client` comes from `originator`, the program that made the session. **`ide` is a new value,** for an
  extension in an editor. It is not `app`, because the desktop app is another program. A program that is not in
  the list is `null`, because anyone can write a name there. `source` is never used: the desktop app and the
  extension both write `vscode`.
- **What the desktop app imported from other agents is left out, turn by turn.** It is a copy of what stintd reads
  where it came from, so it would count twice, and every row has the time of the import. The user can go on with such a
  session, which adds to the same file, so leaving out whole files would lose what Codex did.
- A turn in an imported thread counts when it began after `imported_at` in the app's own list,
  `external_agent_session_imports.json`, **and** Codex left a sign of its own in it: a `turn_context`, a
  `token_usage_record`, a `turn_attribution`, or a review. None is in a copy, and one is enough, because Codex leaves
  out the `turn_context` of a later turn when nothing changed. The time alone is not enough, because the app writes the
  files first and the list after them, also when it adds to a copy, and an event that is saved once cannot be taken
  back. For the same reason the second rule holds for a thread whose `history_mode` is `legacy` and that is not listed.
  There it ends with the first turn of Codex, except for a turn with the name of a copied one, because older versions
  leave no sign in later turns.
- From the list only the ids of the threads and the times are used. It is read again when it changes, and what it
  said is not forgotten when it cannot be read, because the app does not replace it in one step.
- Codex goes on counting from the total of the copy. So that total is where its own turns start, if a call is not
  written down by itself.
- `T3 Code` as `originator` gives `client` `sdk` and a hint for the orchestrator `t3code`, as the entrypoint of Claude
  does in [decision 12](0012-claude-sdk-client-and-entrypoint-orchestrator.md). It names who made the
  session and not who runs it now, so what is seen live or saved by T3 Code wins.
- An event's id is made from ids that Codex writes down, with the thread or turn in front, because not every
  provider gives unique ones. A copy in a fork keeps them, so it counts once. Only the part that Codex or
  the provider gave is exported as the agent's own id.
- A subagent is not a session. Its calls and tools belong to the turn at the top, as with other agents.
- Live state comes from the lock that Codex holds for each open session, and from the last turn in its file.
  `blocked` is not in either, so only a hook or T3 Code can say it.
- A call has a cost only when OpenAI publishes every price it needs. A service tier that is not standard or
  Fast has none. The file of an automatic reviewer that does not name its tier says nothing about the price. When both
  files of a review have the call, the one that knows the price counts.

**Considered, not chosen:**

- *Codex's database.* It has only a total for each session, and its file name has a version in it.
- *Keeping `logs` as the default.* Most users never turn the receiver on, so they would see no usage.
- *Counting both, and matching them by id.* Decision 16 says why not.
- *Asking Codex's own server.* It would have to be started, and it can change what Codex saves.

**Cost:** if the receiver was off for a part of the time before the update, the usage of that part is not counted.
The format is undocumented and can change, which the canary notices for the CLI only. Real sessions of the CLI and
of the desktop app for Linux were checked, but none of the editor extension, the SDK, or T3 Code. Codex can compress
old files, which stintd cannot read, so their usage is missing if it was not saved before.
