# Events

This is the contract between a source and everything after it, and a stable
events format for comparing parser output. `stintd events FILE...`
prints it: one JSON object per line, sorted keys, no spaces, UTF-8 unescaped.

An implementation is correct when it turns `tests/fixtures/claude` and
`tests/fixtures/antigravity-acp` into the `expected.jsonl` in each, byte for byte.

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
  turn and call in T3 Code's Antigravity folders has the same hint, used in the same way. `agent`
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
| `client` | The program it ran in, such as `cli`, `claude-desktop`, `cowork`, `sdk`, or `acp`, or `null` |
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

| | Claude Code and Desktop | Antigravity CLI, app, and ACP server | Grok Build CLI 2 | Grok Build app | OpenCode 2 |
|---|---|---|---|---|---|
| Read from | Transcript | Transcript, and exact times from its database | `usage.json` and the session database | Its database | Its database |
| Model calls | Each one | Each one | One sum per turn and model | One per turn, without tokens | Each one |
| `reasoning` | Yes | `null` | Yes | Not recorded | Yes |
| Cache writes | 5 minutes and 1 hour | Not recorded | A total, kept as `cache_write_5m` | Not recorded | A total, kept as `cache_write_5m` |
| Subagents | Yes | Yes | Not recognised yet | Yes | Yes |
| Session title | Yes (`custom-title`, `ai-title`, `summary`) | Not recorded | Yes (`meta.json`) | Yes | Yes |
| Prompts, replies, tools | Yes | Yes | Yes | Yes | Yes |

- An Antigravity or Grok turn that never got a final answer before the next one is
  `interrupted`.
- When a Grok CLI turn is cut off, by Ctrl+C or a closed terminal for example, Grok ends it
  without writing down its tokens. Its `tokens` is `null`, so its usage is missing from the
  totals. After a crash the turn has no end either, until another one begins.
- An Antigravity summary of the conversation has tokens but no model.
- Grok charges more for a prompt of 200,000 tokens or more. Single prompts are not
  recorded, so the average prompt of the turn decides, and the price is less certain.
- A Grok turn that was undone still counts, because its tokens were used. Its `origin`
  is `unknown`.

- The Grok Build app, once called Cursor, has a place for token counts but leaves them at
  zero. So `tokens` is `null`, its turns have no cost, and `stintd usage` leaves them out.
- `client` is `cli` or `app` for Antigravity and Grok, and `acp` for Antigravity's ACP server.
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

## Known limits

- If two forks of the same session both contain a turn that the original does not,
  it is counted once but may be credited to either fork.
- A stale copy of a session that was saved in an earlier pass keeps its incomplete
  numbers.
- Grok sessions from before version 2, and OpenCode before version 2
  are not read.
- A session that ran in herdr while stintd was not running has no `orchestrator`. T3 Code keeps
  a list of its sessions, so those are found later too.
- A T3 Code session that is opened again in a terminal outside of herdr still counts as
  `t3code`.
- Time to first token is not in the transcripts, so it is not reported.
