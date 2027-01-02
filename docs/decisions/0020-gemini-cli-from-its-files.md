# 20. Read Gemini CLI from its files, and its helper calls from its telemetry

2027-01-01. Accepted. **Replaces a part of [decision 16](0016-loopback-otlp-receiver.md), for Gemini CLI only:**

- Its default input is `files`, not `logs`.
- "Each agent has one input" no longer holds. With `files`, its helper calls also count, from its telemetry.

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
- **With `files`, log records of helper calls count as well, and no others**, from the file below or from the receiver. The roles are a list. One that is not on it is
  left out, because too little is better than twice. The safety checker says `subagent` without being one, and is known by
  its `prompt_id`. A sender is told how many records the receiver left out, as for any input that does not count.
- Such a call has an id that starts with `otlp:helper-`. So it is known later too, and does not look like the telemetry from
  before this decision, after which the files would stop counting.
- A helper call belongs to its session and to no turn. The `prompt_id` in the record is in no file, and guessing the turn from
  the time would be wrong for the choice of a model, which happens before the turn is written.
- **Failed attempts stay missing.** When an answer is unusable, Gemini CLI asks again and writes only the good one to the file.
  The record of the bad one is the same: role `main`, with tokens. Another event says that an attempt failed, but only with the
  session, the model, and the time. With subagents that run at once, that can mean several requests.
- **The telemetry goes to a file on this computer, `~/.gemini/stintd-telemetry.log`, and not to the receiver.** Gemini CLI has
  a setting for that, `outfile`. The file has the same records, with the role, the `prompt_id`, and every token count. Nothing
  then depends on stintd running. With the receiver, Gemini CLI waited when stintd was not running: at its exit it sends what
  is left, and its exporter tries a refused connection five times, with a pause that grows from one second, and then prints
  errors. None of its settings changes that. `OTEL_EXPORTER_OTLP_TIMEOUT` ends the wait, but not the errors, and only the
  environment can set it. Measured with version 0.74.1, `gemini -p`, and a model that answers at once:

  | Telemetry, while stintd is not running | Time, median | Errors |
  |---|---|---|
  | Off | 1.7 s | No |
  | To the receiver | 9.5 s | Yes |
  | To a file | 1.7 s | No |

- **stintd empties that file.** Gemini CLI only ever adds to it, about 0.2 MB for each `gemini -p` and 10 MB for each hour that a
  session is open. Nobody else needs it. Only what is saved is taken out. While a session has the file open it must not
  get shorter, or that session could lose what it writes, so then only the space is given back.
- **When stintd stops reading the file, it turns the telemetry off again and says so**, because the file would only grow:
  with `stintd service remove`, and when the source, its folder, or its input is changed. That is the way back from what the
  user agreed to, so it needs no new question.
- The file is beside Gemini CLI's settings, because that folder always exists when those settings are read. Without the folder
  Gemini CLI ends at once, without a word. For the same reason the setting says `$HOME`: the container of Gemini CLI has the
  same settings, and another home folder.
- **`stintd init` offers to turn the telemetry on, in Gemini CLI's own settings.** Otherwise few would find it, and the totals
  would be too low without a sign. It is the first time that stintd writes a file of an agent, so:
  - It asks first, and the default is yes. So before the question it says in short, literal words why: the session files leave
    out the helper calls, and nothing is counted twice. It says what changes: the path of each file, each setting, and what
    the telemetry has in it. And it says the exact command that undoes it. Without questions only `--gemini-telemetry`
    turns it on.
  - Only the `telemetry` block changes. The file as it was is kept beside it. All files are written at once at the end, or none.
  - `logPrompts` is off. Gemini CLI still writes down its command line, with the prompt of `gemini -p`, and its system
    instructions. So only the user can read the file, and stintd keeps none of that.
  - A later no, or `--gemini-telemetry off`, undoes it. What the user changed since stays.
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
- *Sending the telemetry to the receiver, with a warning about the wait.* A tool that watches an agent must not make it slower.
  It would also need the receiver to be on, and its token in Gemini CLI's settings.
- *A file in stintd's own folder.* If that folder is removed, Gemini CLI no longer starts.
- *Changing the settings without a question, or only documenting them.* The first is not for stintd to decide, and the second
  would leave most totals too low.
- *Estimating the helper calls.* An unknown value stays unknown.
- *Guessing the live state from the age of the last row.* A long tool or a question looks the same as a crash.

**Cost:** without the telemetry, totals are lower than what Google counts, mostly for someone who searches the web a lot or
uses long conversations. Failed attempts are missing always. Helper calls are counted up to five minutes later than
the others. While stintd is not running, the file with the telemetry grows. The format of the files is undocumented and can change,
which the canary notices for a simple turn only. It also notices when the calls in the files are no longer `main`, but not when
a helper call gets a new role.
