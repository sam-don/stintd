# Events

This is the contract between a source and everything after it, and a stable
events format for comparing parser output. `stintd events FILE...`
prints it: one JSON object per line, sorted keys, no spaces, UTF-8 unescaped.

An implementation is correct when it turns `tests/fixtures/claude`, `tests/fixtures/codex`,
`tests/fixtures/copilot-cli`, `tests/fixtures/gemini-cli`, and `tests/fixtures/antigravity-acp` into the `expected.jsonl` in
each, byte for byte. The same goes for `tests/fixtures/grok-sdk`, whose databases `make_sdk()` in `tests/make_fixtures.py`
writes.

## Shared rules

- Times are whole nanoseconds since 1970. Costs are whole nano-dollars.
- `null` means not known. It is never replaced by zero or a guess.
- Fields marked *content* are `null` unless content was asked for. Only about the first
  20,000 characters of each text are kept, and JSON that is cut stays valid.
- Each turn and model call appears once, even when a forked session or a subagent
  starts with a copy of another transcript, or the same session is copied into
  another profile.
- If a stale unfinished copy is read in an earlier pass, its incomplete numbers
  stay. When both copies are read together, the finished event wins.
- The [OTLP receiver](receiver.md) can save a call from metrics with only its input or only its
  output. It is completed if the rest arrives.
- Cowork and Antigravity's app and ACP server take `client` from the source, not from
  the folder name.
- `orchestrator` is left `null` by parsers and by `stintd events`, and filled in when the
  event is saved or read for reports
  ([decision 11](decisions/0011-orchestrator-field-and-label.md),
  [decision 12](decisions/0012-claude-sdk-client-and-entrypoint-orchestrator.md),
  [decision 14](decisions/0014-t3-code-antigravity-folders.md)). Claude's
  `entrypoint: "t3-code"` is kept as a per-event hint for `t3code` covering only the turns and
  calls written under that entrypoint; it is used only when the session has no saved or live
  origin and live detection did not report it as seen running in neither orchestrator. Every
  turn and call in T3 Code's Antigravity folders, and in a Codex thread that T3 Code made, has the same
  hint, used in the same way. `agent`
  and `client` stay as the agent's own files give them.
- Events from the [OTLP receiver](receiver.md) have the `agent` that sent them. Ids that start with `otlp:` were
  made by stintd, from the trace and span or from the content of a record, and are not exported as the
  agent's own. `origin` is `unknown`, `project` is `null`, and `start_ns` equals `end_ns`
  when a log record does not say how long a request took.
- `project` is an absolute path of at most 4,096 characters. Anything else is
  `null`. Cowork's project is always `null`, because its `cwd` may be a sandbox
  path. Claude Code uses `cwd`, and if that path or one of its parents encodes to
  the transcript folder name, that parent is the project. `stintd events` prints
  `project` as `null` unless `--content` is given. Export of the project is a
  separate setting, `project-path`. The default sends neither the path nor the
  folder name.

## `turn`

One request and everything done in response.

| Field | Meaning |
|---|---|
| `agent`, `session_id`, `id` | Which agent, session, and turn |
| `origin` | `human`, `agent`, `system`, or `unknown` |
| `start_ns`, `end_ns` | From the request to the last output or tool result |
| `outcome` | `completed`, `error`, `interrupted`, or `null` while it may be running |
| `client` | The program it ran in, such as `cli`, `app`, `ide`, `claude-desktop`, `cowork`, `sdk`, or `acp`, or `null` |
| `orchestrator` | The program that ran the agent, `herdr` or `t3code`, or `null` when that is not known |
| `project` | The full local folder the turn ran in, or `null` when the agent does not record one |
| `title` | Session title when the agent records one, *content* |
| `prompt` | *Content* |

Task notices, conversation summaries, and reminders added by the program are not
turns.

## `model_call`

| Field | Meaning |
|---|---|
| `turn_id`, `id` | A subagent's calls belong to the turn that launched it |
| `model`, `stop_reason`, `error` | As the agent reported them |
| `start_ns` | When the prompt or tool result before it arrived, the closest known time to when the request was sent |
| `end_ns` | The last output |
| `complete` | `false` while more output or tool results may arrive |
| `tokens` | See below |
| `calls` | How many requests this covers. More than 1 when the agent records only a sum |
| `cost_nano_usd` | Estimate at the public API price or the user's own price, or `null` when the price is not known |
| `subagent_id`, `subagent_name`, `parent_tool_id` | The subagent and the tool call that launched it |
| `provider` | Who served the model, when the agent can use several, or `null` |
| `client` | As for a turn |
| `orchestrator` | As for a turn |
| `project` | As for a turn. A main-session call takes its turn's project. A subagent's call takes the folder the subagent ran in |
| `output` | *Content* |

Token buckets never overlap: `input`, `cache_read`, `cache_write_5m`,
`cache_write_1h`, and `output`. `reasoning` is part of `output`, or `null` when the
agent does not say.

## `tool_call`

| Field | Meaning |
|---|---|
| `id`, `model_call_id`, `turn_id`, `name` | The tool and the model call that asked for it, or `null` when the agent does not say |
| `start_ns` | When the model asked. This includes time spent waiting for permission |
| `end_ns` | When the result arrived, or `null` |
| `error` | Whether the result was an error |
| `input`, `output` | *Content* |

## What each agent records

| | Claude Code and Desktop | Antigravity CLI, app, and ACP server | Grok Build CLI 2 | Grok Build app | Grok Build SDK | OpenCode 2 | Codex | Copilot CLI |
|---|---|---|---|---|---|---|---|---|
| Read from | Transcript | Transcript, and exact times from its database | `usage.json` and the session database | Its database | Its databases | Its database | Its rollout files | `events.jsonl` of each session |
| Model calls | Each one | Each one | One sum per turn and model | One per turn, without tokens | One sum per run | Each one | Each one | Each one |
| `reasoning` | Yes | `null` | Yes | Not recorded | Yes | Yes | Yes | Yes, or `null` |
| Cache writes | 5 minutes and 1 hour | Not recorded | A total, kept as `cache_write_5m` | Not recorded | A total, kept as `cache_write_5m` | A total, kept as `cache_write_5m` | A total, kept as `cache_write_5m` | A total, kept as `cache_write_5m` |
| Subagents | Yes | Yes | Not recognised yet | Yes | Not recognised yet | Yes | Yes | Yes |
| Session title | Yes (`custom-title`, `ai-title`, `summary`) | Not recorded | Yes (`meta.json`) | Yes | Yes, the name of the agent | Yes | Yes (`session_index.jsonl`) | Yes (`workspace.yaml`) |
| Prompts, replies, tools | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Yes |

- Gemini CLI has [a section of its own](#gemini-cli).
- An Antigravity or Grok turn that never got a final answer before the next one is
  `interrupted`.
- An Antigravity summary of the conversation has tokens but no model.

- `client` is `cli` or `app` for Antigravity, and `acp` for its ACP server.
  That is how T3 Code runs Antigravity, with data folders of its own:
  `~/.t3/userdata/providers/antigravity/<instance>/antigravity-acp`, or below `$T3CODE_HOME`.
- Claude Desktop's Code tab shares Claude Code's folder. `client` tells them apart.
  Cowork sessions have folders of their own. Newer ones run in Anthropic's cloud and
  leave nothing to read.
- Claude Agent SDK entrypoints (`sdk-ts`, `sdk-py`, `sdk-cli`) and known orchestrators
  that drive Claude through the Agent SDK (`t3-code`) all report `client` as `sdk`, so
  SDK runs share one client series and `client` does not repeat `orchestrator`. When
  `entrypoint` is `t3-code`, the parser also keeps a `t3code` orchestrator hint covering
  only the turns and calls written under that entrypoint (reset whenever another
  `entrypoint` appears), used only when the session has no saved or live origin and live
  detection did not report it as seen running in neither orchestrator. Events saved before
  this change keep `t3-code` or `sdk-ts`.
- OpenCode makes titles with extra model calls. It adds them to the session's total only,
  so they are missing here.
- When a model has no known price, OpenCode's own figure is used if it has one.
- A Bedrock ARN reported as a model name can contain an AWS account id. An alias
  changes the price only; the reported name is still exported.
- An OpenCode session from before version 2 does not mark where turns end. There, a turn
  ends when the model stops.

### Codex

stintd reads the rollout files in `~/.codex/sessions` and `~/.codex/archived_sessions`, or below
`$CODEX_HOME` ([decision 19](decisions/0019-codex-from-its-files.md)). The format is undocumented. It was
read from Codex 0.180.0 and its source.

| `client` | The program that made the session, in `originator` |
|---|---|
| `cli` | `codex-tui`, `codex_cli_rs`, or `codex_exec` |
| `app` | `Codex Desktop` |
| `ide` | `codex_vscode`, the editor extension |
| `sdk` | `codex_sdk_ts`, and `T3 Code`, which is also a hint for `orchestrator` |
| `null` | Anything else |

- `originator` names who made the session. It stays the same when another program goes on with it. The field
  `source` is not used: the desktop app writes `vscode` there, like the extension.
- **What the desktop app imported does not count.** It can copy the sessions of other agents, such as Claude Code, into
  threads of its own, and keeps them in step. stintd reads those agents itself. If you go on with such a session in
  Codex, that is added to the same file, and **counts from there**. Each turn is looked at by itself. It is a copy when
  it began no later than the time of the import in `external_agent_session_imports.json`, or when Codex left no sign of
  its own in it: its settings (`turn_context`), its tokens (`token_usage_record`), who asked for it
  (`turn_attribution`), or a review. So the file is also understood before the app lists it. From that list stintd uses
  only the ids of the threads and the times.
  `stintd doctor` says how many turns were left out.
- A user's request or a review is a turn. Summarising the conversation and a shell command that the user
  runs are not. The model call of a summary counts, without a turn.
- `origin` is `human` for a request in the CLI, and `system` for one that Codex makes itself, for a
  goal for example. T3 Code does not tell Codex who asked, so there it is `unknown`.
- Since about version 0.154, Codex writes down each model call with its tokens. Before that, a call is the
  increase of a running total.
- Calls and tools of a subagent belong to the turn at the top. An automatic review of a command is a call
  with the subagent name `guardian`. It is in two files and counts once.
- A fork can begin with a copy of the other session. What was copied keeps its ids and counts once.
- Checked with real files: the CLI and `codex exec` in version 0.180.0, and the desktop app for Linux, 26.1218.102019
  with Codex 0.180.0-alpha.5.1. Of the app that is who made a session, its turns, models, and tokens, and what an
  imported session looks like, also when the user goes on with it, but not its live state. The editor extension, the
  SDK, T3 Code, subagents, forks, reviews, and older versions are known from source code only.
- The cost is an estimate at OpenAI's public API price, not what a subscription charges. There is none for
  a model without a published price, such as `codex-auto-review`, for Flex, for a cache write when OpenAI does not
  publish its price, as with `gpt-5.5` and `gpt-5.4`, and for a review in a session that uses Fast, unless the file of
  the review names a service tier that has a price. Web searches have a price of their own, which is not in it.
- Codex can run models of other makers. A trace names the provider of a model call as Codex does, and none for a turn.
- A tool has an error when Codex says that it failed. It does not say so for a command inside the tool that runs
  code (`exec`), or for any command in a session whose `history_mode` is not `paginated`.

Not read:

- Rollouts that Codex has compressed (`.jsonl.zst`), because the standard library of Python 3.11 cannot open
  them. Codex 0.180.0 only does this when it is turned on. `stintd doctor` says how many there are.
- Sessions that are not saved (`--ephemeral`), and those in OpenAI's cloud.
- A model call that was cut off or came without token counts. Codex does not write down what it used.

### GitHub Copilot CLI

stintd reads `session-state/<id>/events.jsonl` in `~/.copilot`, or in `$COPILOT_HOME`
([decision 21](decisions/0021-copilot-cli-from-its-files.md)). The format is undocumented. It was read from what
version 1.0.129 writes. The agent is `copilot-cli`. In settings and hooks, `copilot` and `github-copilot` mean the same.

| `client` | The program that made the session, in `client_name` of `workspace.yaml` |
|---|---|
| `cli` | `github/cli` |
| `app` | `github/autopilot`, the Copilot app. **Not checked** |
| `ide` | `vscode-agent-host`, VS Code. **Not checked** |
| `null` | Anything else. Programs that use its ACP server or SDK write a name of their own |

- A prompt and everything until the next one is a turn. A message that the user sends while the agent works belongs to
  the same turn. Summarising the conversation (`/compact`) and a command that the user runs (`!`) are not turns. The
  model calls of a summary count, without a turn when the user asked for it. They are saved as one sum.
- `origin` is `human` for a prompt in the CLI, `system` when Copilot goes on by itself, and `agent` when another agent wrote
  the prompt. In other programs it is `unknown`.
- A turn that was running when the program was killed is `interrupted` once the session is opened again. Its running tool
  never gets an end, because Copilot does not know it.
- A fork (`/fork`) begins with a copy of the other session. What was copied keeps its ids and counts once, for the
  session it came from. Going back (`/rewind`) removes nothing from the file, so what was used still counts.
- With `COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES`, Copilot splits a large file into `events.1.jsonl` and so on, and repeats
  the conversation in the new one. stintd reads all parts and skips what is repeated.
- Calls and tools of a subagent belong to the turn at the top.
- Copilot counts cached tokens as part of the input. stintd takes them apart. `reasoning` is `null` when the model or its
  provider does not report it.
- **The cost is an estimate at the public API price, not the AI credits that GitHub charges.** For a few models that is
  GitHub's own published price. There is none for a model without a published price, and for a cache write of a model that
  you bring yourself when it depends on how long the cache keeps it.
- Checked with the real CLI: turns, tools, a subagent, a summary, a fork, going back, a message during a turn, a split file,
  an interrupted and a failed turn, a killed program, and waiting for a permission and for an answer. Except for a few small
  requests this was with a fake model. The Copilot app, VS Code, the Copilot SDK, and T3 Code were not checked.

Not read:

- Sessions of versions that do not write down what each call used (`session.usage_record`). They have turns and tools,
  but no model calls. Which version began with it is not known.
- A model call that failed or was cut off. Copilot does not write down what it used.
- Copilot's cloud agent, code review, and completions in an editor.

### Gemini CLI

stintd reads the sessions in `~/.gemini/tmp/<project>/chats`, or below `$GEMINI_CLI_HOME/.gemini`
([decision 20](decisions/0020-gemini-cli-from-its-files.md)). The format is undocumented. It was read from Gemini CLI
0.74.1 and its source.

| | Gemini CLI |
|---|---|
| Model calls | Each one in the conversation and in subagents. **The ones below only with its telemetry** |
| `input` | The prompt without what came from the cache, and what Google's own tools read |
| `output`, `reasoning` | The answer and the thoughts. `reasoning` is the thoughts |
| Cache writes | Not recorded |
| Subagents | Yes. Their calls and tools belong to the turn that launched them |
| Session title | Yes (`summary`), but Gemini CLI writes it at its next start, when most turns are already saved |
| Prompts, replies, tools | Yes. The prompt is what the user typed. Thoughts are never kept |
| `client` | `null`. Nothing in the file says which program ran it |
| Live state | Only from [hooks](hooks.md#gemini-cli) |

**Some usage is not in the files.** Gemini CLI also calls models for work of its own, and does not write these calls down:
searching and fetching the web, choosing a model (`auto`), shortening a long conversation, making titles, looking for
loops, and correcting edits. In one real run with a web search that was an eighth of the tokens. Its telemetry has these
calls, and `stintd init` offers to [turn it on](receiver.md#gemini-cli). Gemini CLI then writes it to
`~/.gemini/stintd-telemetry.log`, which stintd reads every five minutes. The calls are added to their session, with an id that
starts with `otlp:helper-`, and with `turn_id` and `project` `null`. An attempt that failed and was made again is missing
either way.

- A turn is `completed` when the model answers without asking for a tool. It is `interrupted` when the user cancels it,
  goes back to before it, or asks for something else first. Gemini CLI takes back a request that failed in the
  same way as one that was cancelled, so that is `interrupted` too.
- A request without any answer has no `outcome` and is not saved, unless Gemini CLI took it back. Context that Gemini CLI
  adds looks the same.
- What was undone with `/rewind` still counts, because its tokens were used.
- `origin` is `human`. A program that runs Gemini CLI looks the same as a user.
- When Gemini CLI shortens a long conversation, it writes the last messages again with new ids. Those are not new turns.
- A session started with `--session-file` begins with a copy of another one. The copy keeps its ids and counts once. If
  the conversation was shortened before, its last turn can count twice, but never its tokens.
- While several subagents run at once, nothing says which is which. In older versions the same goes for one subagent, until
  the tool that launched it ends. So their calls are saved up to ten minutes later. If it is still not known then,
  `subagent_name` and `parent_tool_id` are `null`.
- `project` is from the file `.project_root` beside the sessions, and only when it agrees with the hash in the
  session. Folders from older versions do not have one.
- The cost is an estimate at Google's public API price for text, not what a subscription charges. Google's page has no
  price for some models, such as `gemini-2.5-pro`, and then it is `null`. Searches have a price of their own, which is
  not in it.
- Gemini CLI deletes sessions after 30 days, unless `general.sessionRetention` says otherwise. What was saved stays.
- Checked with real files of the CLI in version 0.74.1: turns, tools, a subagent, resuming, `--session-file`, and a
  shortened conversation. Files of older versions (`.json`), editors, and programs that use its SDK are known from
  source code only.

Not read: other files in that folder, such as `logs.json` and checkpoints.

### Grok Build

Cursor became the Grok Build desktop app on 30 November 2026, and its command line merged into
Grok Build's. Folders, packages, and T3 Code still say "Cursor". In stintd all of it is one agent,
`grok`, and `client` says which part ran ([decision 17](decisions/0017-grok-build-is-one-agent.md)):

| `client` | Source id | What it is | Read from |
|---|---|---|---|
| `cli` | `grok` | Grok Build CLI 2 | `~/.grok/agent-host/sessions`, or below `$GROK_HOME` |
| `app` | `grok-app` | The editor of the desktop app | `Cursor/User/globalStorage/state.vscdb` in the folder for app data, `~/.config` on Linux |
| `sdk` | `grok-sdk` | Local agents that a program runs with `@cursor/sdk`, as T3 Code does | `~/.cursor/projects/<workspace>/sdk-agent-store` |

- Grok Build also runs models of other makers. So a trace names xAI as the provider only for a model
  whose name starts with `grok-`, and otherwise has no provider. With the SDK, `model` is the one
  that the program asked for.
- When a CLI turn is cut off, by Ctrl+C or a closed terminal for example, Grok ends it
  without writing down its tokens. Its `tokens` is `null`, so its usage is missing from the
  totals. After a crash the turn has no end either, until another one begins.
- The app has a place for token counts but leaves them at zero. So `tokens` is `null`, its turns
  have no cost, and `stintd usage` leaves them out.
- With the SDK, one run is one turn. Its tokens are written when it ends. A run that was cut off can
  have none, and then its `tokens` is `null`. A run that is still going, or whose process was killed,
  is saved once the SDK marks its end, which it does when the agent is next used. Then the turn ends
  with its last step.
- The SDK does not record a cost, so it is estimated at the public API price. That is not what a
  subscription charges.
- T3 Code names an SDK agent after an id of its own. That is not a title, so `title` is `null`.
- Grok charges more for a prompt of 200,000 tokens or more. Single prompts are not
  recorded, so the average prompt of the turn decides, and the price is less certain.
- A turn that was undone still counts, because its tokens were used. Its `origin` is `unknown`.

Not read:

- The Agents Window of the desktop app. One report says that it keeps sessions in
  `~/.grok/agent-host-daemon`. That is unconfirmed, because no real one could be checked.
- Sessions of the command lines from before CLI 2: `~/.cursor/chats` and `~/.cursor/acp-sessions` of
  Cursor's, and `~/.grok/sessions` of Grok's.
- SDK agents whose program uses a store of its own, and cloud agents.

## Known limits

- OpenCode sessions from before version 2 are not read.
- If two forks of the same session both contain a turn that the original does not,
  it is counted once but may be credited to either fork.
- A stale copy of a session that was saved in an earlier pass keeps its incomplete
  numbers.
- A session that ran in herdr while stintd was not running has no `orchestrator`. T3 Code keeps
  a list of its sessions, so those are found later too.
- A T3 Code session that is opened again in a terminal outside of herdr still counts as
  `t3code`.
- Time to first token is not in the transcripts, so it is not reported.
