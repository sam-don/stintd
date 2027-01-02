# 20. Read Gemini CLI from its files, and its helper calls from its logs

2027-01-01. Accepted. **Replaces a part of [decision 16](0016-loopback-otlp-receiver.md), for Gemini CLI only:**

- Its default input is `files`, not `logs`.
- "Each agent has one input" no longer holds. With `files`, its helper calls also count, from its logs.
- `stintd init` can turn on the receiver with a yes to Gemini CLI's telemetry, and the default of that question is yes.

The rest of decision 16 stays, also for Gemini CLI, and all of it for every other agent.

Until now stintd knew Gemini CLI only from its log records, which need a setting and the receiver, and from its hooks.
Gemini CLI also saves each session in a file, with turns, tools, the project, and the tokens of each answer. But it calls
models for work of its own too, such as a web search or the summary of a long conversation. Those helper calls are in its
telemetry and in no file.

Decision 16 has one input for each agent because a request has no id that is the same in every input. That is so here as
well. But to add what the files lack, no id is needed, only a sign of which requests those are. Each log record of a
request has a `role`. In the source of version 0.74.1, a session file gets its token counts in one place, which only sees
`main` and `subagent`. Every helper call goes past it, as `utility_…`. Made-up sessions with a web search, subagents that
ran at once, `auto`, and shortened conversations confirmed it call by call.

**Decision:**

- **The default input of Gemini CLI is `files`, not `logs`.** Someone who chose an input keeps it, and what was received
  before stays, by the rule of [decision 19](0019-codex-from-its-files.md).
- **With `files`, log records of helper calls count as well, and no others.** The roles are a list. One that is not on it is
  left out, because too little is better than twice. The safety checker says `subagent` without being one, and is known by
  its `prompt_id`. The sender is told how many records were left out, as for any input that does not count.
- Such a call has an id that starts with `otlp:helper-`. So it is known later too, and does not look like the telemetry from
  before this decision, after which the files would stop counting.
- A helper call belongs to its session and to no turn. The `prompt_id` in the record is in no file, and guessing the turn from
  the time would be wrong for the choice of a model, which happens before the turn is written.
- **Failed attempts stay missing.** When an answer is unusable, Gemini CLI asks again and writes only the good one to the file.
  The record of the bad one is the same: role `main`, with tokens. Another event says that an attempt failed, but only with the
  session, the model, and the time. With subagents that run at once, that can mean several requests.
- **`stintd init` offers to turn the telemetry on, in Gemini CLI's own settings.** Otherwise few would find it, and the totals
  would be too low without a sign. It is the first time that stintd writes a file of an agent, so:
  - It asks first, and the default is yes. So before the question it says in short, literal words why: the session files leave
    out the helper calls, and nothing is counted twice. It says what changes: the path of the file, each setting, the
    receiver, and the path of the copy. And it says what it costs, and the exact command that undoes it. Without questions
    only `--gemini-telemetry` changes anything.
  - Only the `telemetry` block changes. The file as it was is kept beside it. All files are written at once at the end, or none.
  - `logPrompts` is off, so no content is sent even to this computer.
  - A later no, or `--gemini-telemetry off`, undoes it. What the user changed since stays.
  - While Gemini CLI still sends to stintd, `stintd config set otlp-receiver off` and `stintd service remove` do what they
    are told, and then warn about the cost and show the command that undoes it. They do not change the file of an agent
    without being asked. If the port of the receiver changes, `init` says so.
  - If the telemetry already goes elsewhere, the default is no. A file with comments is not changed, because Python's library
    would lose them.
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
- *Only the files.* That was the first plan. It needs no setting, but the totals are too low, and nothing in the files says by
  how much.
- *Matching the calls in the files and the logs by time and tokens, to find failed attempts.* They often agree, but two
  requests can have the same numbers, and a wrong match loses or repeats usage without a sign.
- *Changing the settings without a question, or only documenting them.* The first is not for stintd to decide, and the second
  would leave most totals too low.
- *Estimating the helper calls.* An unknown value stays unknown.
- *Guessing the live state from the age of the last row.* A long tool or a question looks the same as a crash.

**Cost:** without the telemetry, totals are lower than what Google counts, mostly for someone who searches the web a lot or
uses long conversations. Failed attempts are missing always. While stintd is not running, or its receiver is off, Gemini CLI with
telemetry waits about eight seconds longer to exit and may print export errors. The format of the files is undocumented and can change,
which the canary notices for a simple turn only. It also notices when the calls in the files are no longer `main`, but not when
a helper call gets a new role.
