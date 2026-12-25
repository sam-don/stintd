# Events

This is the contract between a source and everything after it, and between the
Python and [Blood](blood-experiment.md) versions of a parser. `stintd events FILE...`
prints it: one JSON object per line, sorted keys, no spaces, UTF-8 unescaped.

An implementation is correct when it turns `tests/fixtures/claude` into
`expected.jsonl`, byte for byte.

## Shared rules

- Times are whole nanoseconds since 1970. Costs are whole nano-dollars.
- `null` means not known. It is never replaced by zero or a guess.
- Fields marked *content* are `null` unless content was asked for.
- Prompts, replies, and tool data are read from Claude Code only.
- Each turn and model call appears once, even when a forked session or a subagent
  starts with a copy of another transcript.

## `turn`

One request and everything done in response.

| Field | Meaning |
|---|---|
| `agent`, `session_id`, `id` | Which agent, session, and turn |
| `origin` | `human`, `agent`, `system`, or `unknown` |
| `start_ns`, `end_ns` | From the request to the last output or tool result |
| `outcome` | `completed`, `error`, `interrupted`, or `null` while it may be running |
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
| `cost_nano_usd` | Estimate at the public API price, or `null` when the price is not known |
| `subagent_id`, `subagent_name`, `parent_tool_id` | The subagent and the tool call that launched it |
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

| | Claude Code | Antigravity CLI | Grok Build CLI 2 |
|---|---|---|---|
| Read from | Transcript | Transcript, and exact times from its database | `usage.json` and the session database |
| Model calls | Each one | Each one | One sum per turn and model |
| `reasoning` | Yes | `null` | Yes |
| Cache writes | 5 minutes and 1 hour | Not recorded | A total, kept as `cache_write_5m` |
| Subagents | Yes | Yes | Not recognised yet |

- An Antigravity or Grok turn that never got a final answer before the next one is
  `interrupted`.
- An Antigravity summary of the conversation has tokens but no model.
- Grok charges more for a prompt of 200,000 tokens or more. Single prompts are not
  recorded, so the average prompt of the turn decides, and the price is less certain.
- A Grok turn that was undone still counts, because its tokens were used. Its `origin`
  is `unknown`.

## Known limits

- If two forks of the same session both contain a turn that the original does not,
  it is counted once but may be credited to either fork.
- Claude Desktop and Cowork folders are not read yet, nor are the Antigravity app and
  Grok sessions from before version 2.
- Time to first token is not in the transcripts, so it is not reported.
