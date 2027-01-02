# 21. Read GitHub Copilot CLI from its files, and do not convert its credits

2027-01-01. Accepted.

Until now stintd knew GitHub Copilot CLI only from its hooks, or from the traces it can send. Traces are off by default and
need the receiver. Copilot CLI also writes each session to `events.jsonl` in a folder of its own, with the turns, tools,
subagents, and tokens of every model call.

**Decision:**

- **The agent is `copilot-cli`**, as [its hooks](../hooks.md#github-copilot-cli) already call it. `copilot` and
  `github-copilot`, the name in its traces, are other names of the same agent. stintd changes them to `copilot-cli` in
  what it receives, in hooks, and in settings.
- Its input is `files`. What was received before stays, by the rule of
  [decision 16](0016-loopback-otlp-receiver.md) and [decision 19](0019-codex-from-its-files.md), also when it was saved under
  another name. Saved events keep the name they have, because a new one would make them count again.
- **AI credits are not converted to a cost, and not saved.** GitHub writes down what each call charged, but that is another
  thing than the public price of the tokens, which is what a cost is in stintd. For one model the recorded credits were
  twice the price that GitHub publishes for it today. Mixing both would make the sums mean nothing. A field of its own for
  credits can be added later.
- A model that only GitHub serves has the price that GitHub publishes. GitHub publishes one price for cache writes, the one
  that Anthropic has for five minutes, so that is used for the calls that GitHub serves.
- **The id of a call is made from the session and the number that Copilot gives it, not from the file it is in.** Copies in
  a fork keep both. A subagent has a session id of its own there, so its numbers do not clash. A tool's id has the turn in
  front, because not every model gives unique ones. Only the part that Copilot gave is exported as the agent's own id.
- What a summary of the conversation used is only in the row that ends it, and not in Copilot's own totals. It counts as one
  call event that covers all its requests.
- A message that the user sends during a turn has the `interactionId` of that turn, and belongs to it.
- Rows that Copilot repeats when it splits a large file are skipped, and the older parts are read first.
- `client` comes from `client_name`. Only `github/cli` was seen. The names of the Copilot app and of VS Code come from
  other people's reports. Anything else is `null`, because anyone can write a name there. It is no hint for the
  orchestrator.
- Live state comes from the lock that Copilot holds for each open session, and from the newest rows of its file. Unlike
  Codex, it writes down that it waits for a permission, and a question is a tool without a result.
- Instructions, the text that Copilot adds to a prompt, summaries, why a model failed, and what the user runs with `!` are
  never kept.

**Considered, not chosen:**

- *`copilot` as the name.* It is also the name of an app, a cloud agent, and editor extensions.
- *Reading its traces by default.* They need a setting, and say nothing about sessions from before.
- *The totals at the end of a session.* They are missing when the program is killed, and leave out summaries.

**Cost:** the format is undocumented and can change, which the canary notices for the CLI only. `session.usage_record` is
not in the public types of the Copilot SDK either. Sessions of versions that do not write it have no model calls. The
Copilot app, VS Code, the Copilot SDK, and T3 Code (`githubCopilot`) were not checked with real sessions.
