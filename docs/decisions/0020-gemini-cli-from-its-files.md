# 20. Read Gemini CLI from its files, and leave out its helper calls

2027-01-01. Accepted. Changes the default input of Gemini CLI in
[decision 16](0016-loopback-otlp-receiver.md).

Until now stintd knew Gemini CLI only from its log records, which need a setting and the receiver, and from its hooks.
Gemini CLI also saves each session in a file, with turns, tools, the project, and the tokens of each answer. But it calls
models for work of its own too, such as a web search or the summary of a long conversation. Those helper calls are in its
telemetry and in no file.

**Decision:**

- **The default input of Gemini CLI is `files`, not `logs`.** Someone who chose an input keeps it, and what was received
  before stays, by the rule of [decision 19](0019-codex-from-its-files.md).
- **The usage of helper calls is missing, and [the docs say so](../events.md#gemini-cli).** Who needs the full number of
  tokens chooses `logs`, and then has no turns and tools. One agent has one input, so there is no mix.
- **There is no live state without hooks.** The files name no process, and no file is locked or kept open. A turn without
  an end can be running or be cut off, and stintd does not guess.
- An id of Gemini CLI is used as it is for a turn and a model call, because a copy made with `--session-file` keeps it.
  The id of a tool has that of its answer in front, because not every server gives unique ones, and is exported
  without it.
- **A message of the user is a turn only when nothing shows that Gemini CLI wrote it.** Gemini CLI adds context,
  reminders, and the results of tools as if the user had said them. It also writes kept messages again, with new ids,
  when it shortens a conversation. Those come just before the row that says what was removed, without the time that
  follows every new message.
- A request that got no answer and was not taken back keeps an unknown outcome, so it is not saved. It could be context.
- A subagent is found by the id that its tool gives when it ends. Before that it is found by time, if only one can be meant.
  Otherwise its calls wait, because an event that is saved once cannot be changed.
- `client` is unknown, because the CLI, editors, and the SDK write the same files.
- A folder counts as the project only when its hash is the one in the session.

**Considered, not chosen:**

- *Keeping `logs` as the default.* Most users never turn the receiver on, so they would see no usage.
- *Counting the files, and the helper calls from logs.* Both have the calls of the conversation, and no shared id to tell
  them apart. Decision 16 says why not.
- *Estimating the helper calls.* An unknown value stays unknown.
- *Guessing the live state from the age of the last row.* A long tool or a question looks the same as a crash.

**Cost:** totals from the files are lower than what Google counts, mostly for someone who searches the web a lot or uses
long conversations. The format is undocumented and can change, which the canary notices for a simple turn only.
