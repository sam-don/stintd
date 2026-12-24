# Design

Only the Claude Code session state described under [Live state](#live-state)
exists so far. The rest is the plan.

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

## Events and tokens

Events are session, turn, model call, tool call, and state change. Token buckets
never overlap: `input`, `cache_read`, `cache_write_5m`, `cache_write_1h`, and
`output`. `reasoning` is part of `output` and shown for information.

Agents disagree about whether input includes cached tokens. Each source converts
to these buckets, so nothing later needs to know which agent it came from.

## Delivery

- Events, read positions, and outgoing data are saved in one SQLite transaction.
- Traces and metrics are retried separately, with a size limit.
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
stintd_turns_total{agent, client, host, model, outcome}
stintd_turn_ttft_seconds (histogram)
```

The session id is not a label, because it would grow without limit. Cost is worked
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
- Credentials are kept in their own file and never logged.
