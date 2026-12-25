# Design

Claude Code's session state, the [events](events.md) of four agents, and the service
that sends them exist so far. The rest is the plan.

```text
 agent files, databases          agent telemetry (OTLP)
          |                               |
          v                               v  loopback only
     +------------------- stintd -------------------+
     | sources -> normalised events -> state.db     |
     |                  |                 |         |
     |            live sessions        outbox       |
     +------------------|-----------------|---------+
            unix socket |                 | OTLP/HTTP
          +-------------+---+             +--> traces: Tempo or any OTLP
          |                 |             +--> metrics: Prometheus or any OTLP
     bar plugin       settings app
```

One service runs per machine, because agents keep their data in local files.
With no backend configured, the live view still works.

## Sources

- Each agent has one source that finds its data and reads from a saved position.
  One failing source does not stop the others.
- Each agent has **one authoritative input**, its files or its own telemetry, so
  usage is never counted twice.
- Messages are deduplicated by id across files, because a forked session can copy
  its history into a new file.

## Reading files

- Linux reports changes through inotify, so an idle service sleeps. It looks at every
  file once every five minutes in case something was missed, or every ten seconds if
  Linux will not watch all the folders.
- Only new, complete lines of a file are read. A file that was replaced or rewritten is
  read again from the start.
- Databases are opened read-only, in a way that leaves no files beside them.
- The service never keeps prompts, replies, or tool data in memory, and it forgets an
  event once it is saved.

## Events and tokens

Events are session, turn, model call, tool call, and state change. Token buckets
never overlap: `input`, `cache_read`, `cache_write_5m`, `cache_write_1h`, and
`output`. `reasoning` is part of `output` and shown for information.

Agents disagree about whether input includes cached tokens. Each source converts
to these buckets, so nothing later needs to know which agent it came from.

## Delivery

- What was read, the running totals, and the traces to send are saved in one SQLite
  transaction, so a crash cannot lose or repeat part of it.
- Traces wait in a queue of up to 64 MB. When it is full, the oldest are dropped and
  counted.
- Metrics need no queue. They are running totals, so the next one that arrives covers
  any that failed.
- After a failure everything waits, longer each time up to five minutes. A batch that
  fails goes behind the others. Only data the backend calls invalid is dropped. A wrong
  address or password keeps it.
- A web page in reply means the address is wrong, so the data is kept.
- `stintd doctor` tests each backend with a valid request that has nothing in it, so
  checking never stores anything.
- Span ids are derived from the source data, so a retry cannot create duplicates.
- The first run sends old sessions as traces only. Metrics start at installation,
  or old usage would appear as today's.

## Traces

One trace per turn, joined by `gen_ai.conversation.id`. Attribute names follow a
pinned version of the OpenTelemetry GenAI conventions, which are still changing,
and live in one module.

## Metrics

```text
stintd_tokens_total{agent, client, host, model, type}
stintd_cost_usd_total{agent, client, host, model}
stintd_turns_total{agent, client, host, origin, outcome}
```

`client` is left out when the agent does not say.
A model with no known price has no cost series, rather than a zero one. The session id
is not a label, because it would grow without limit. Cost is worked
out once, from one price file that users can override.

## Live state

| Field | Values |
|---|---|
| `state` | `blocked`, `working`, `done`, `idle`, `error`, `unknown` |
| `reason` | `permission`, `question`, `approval`, `dialog`, `background`, `other` |
| `state_source` | `native`, `log`, `herdr`, `hook`, `inferred` |

Claude Code writes its own state to `<config>/sessions/<pid>.json`. That format is
undocumented and may change, so an unrecognised status is `unknown`. Hooks can
prompt a re-read but never set state alone.

Clients will connect to a unix socket in `$XDG_RUNTIME_DIR`, readable only by the
user, that speaks one JSON message per line. A client gets a snapshot, then
changes. Messages carry a protocol version and a sequence number, so a client can
notice a gap and ask again.

## Privacy

| Mode | What leaves the machine |
|---|---|
| `metadata_only` (default) | Agent, model, tokens, cost, times, and tool names |
| `no_tool_content` | Also prompts and replies |
| `full` | Also tool inputs and results |

- Secrets are masked in every mode, but masking is never perfect.
- Project paths can be sent in full, as the last folder name, or not at all.
- No product telemetry. Incoming telemetry is accepted from this machine only.
- Passwords and tokens are kept in their own file that only the user can read. They are
  never logged or accepted as a command argument, and are sent only to the server they
  were saved for. Redirects are not followed.
