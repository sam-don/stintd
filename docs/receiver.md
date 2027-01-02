# Receiving telemetry from agents

stintd can take OpenTelemetry data from programs on the same computer. Use it for an agent
whose files stintd cannot read, or for a script of your own. It is off by default.

```bash
stintd config set otlp-receiver on
stintd config set otlp-receiver-port 4319   # optional, 4319 is the default
```

`stintd init` asks about it too, and Enter leaves it off. Without questions, `--otlp-receiver on`
turns it on. A running service notices the change by itself, and `stintd doctor` shows whether the
receiver works, and whether it needs a token.

The receiver listens on `127.0.0.1` and `::1`, for OTLP over HTTP: protobuf or JSON, plain or
gzip, at `/v1/traces`, `/v1/logs`, and `/v1/metrics`. There is no gRPC. The port is not 4318,
because an OpenTelemetry Collector or the Compose example may already use that one. What
arrives goes the same way as everything else: into the local history, `stintd usage`, prices,
and, if you set a backend, its traces and metrics.

## A token

Without a token, any user of this computer can send. That is fine on a computer of your own. On
one you share, let only programs with a token send:

```bash
stintd config otlp-receiver token set          # makes a new token, and shows it once
stintd config otlp-receiver token set --own    # asks for one of yours, or reads stdin
stintd config otlp-receiver token clear        # back to no token
```

`stintd init` offers one when you turn the receiver on. Every request then needs the header
`Authorization: Bearer TOKEN`. Anything else is refused with status 401, and nothing of it is saved.
Exporters do not send it again, so give the token to your programs soon after you set it.

| Program | Setting, with your token for `TOKEN` |
|---|---|
| OpenTelemetry SDKs | `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer%20TOKEN"` |
| Claude Code | `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer TOKEN"` |
| Codex | `headers = { "Authorization" = "Bearer TOKEN" }` inside `otlp-http`, beside `endpoint` |
| Gemini CLI | `"otlpHeaders": {"Authorization": "Bearer TOKEN"}` in `telemetry`, or `GEMINI_TELEMETRY_OTLP_HEADERS='{"Authorization": "Bearer TOKEN"}'` |
| `curl` | `-H 'Authorization: Bearer TOKEN'` |

The [OpenTelemetry
specification](https://github.com/open-telemetry/opentelemetry-specification/blob/main/specification/protocol/exporter.md#specifying-headers-via-environment-variables)
takes the format of W3C Baggage, where a space is `%20`. Claude Code documents the same variable
with a plain space. The rows for the three agents are from the documentation linked in their
sections below. Apart from `curl`, none has been tried here with a token.

- stintd saves only a hash of the token, in `credentials.json`, which only you can read. So nobody
  can look the token up, and if you lose it, you set a new one. Deleting that file removes it.
- A new token replaces the old one at once, also for programs that are connected.
- The token keeps out other users. It does not keep out your own programs, because they can read
  the settings where you put it. Anyone who can see the variables or the command line of the
  sending program has it too, so prefer a settings file or a variable to `curl -H`.
- A token that stintd made starts with `stintd_otlp_`, and is masked if it appears in a prompt or in
  tool data. Masking cannot know one of your own everywhere.

## One input per agent

A program can report the same request several times: in a file, in a trace, in a log record,
and in a metric. So each agent is counted from exactly **one input**:

| Agent | Default | Why |
|---|---|---|
| `claude`, `codex`, `copilot-cli`, `gemini-cli`, `antigravity`, `grok`, `opencode` | `files` | stintd reads their files, which say more |
| Every other agent | `traces` | The standard place for them |

Gemini CLI is the one exception: beside its session files, stintd counts [the calls that these never
have](#gemini-cli) from its telemetry. Each record says which kind it is, so nothing counts twice.

Data for an agent from any other input is accepted and not counted. The answer to the sender
says so, and names the command that changes it:

```bash
stintd config input list
stintd config input set claude traces    # files, traces, logs, metrics, or off
stintd config input unset claude         # back to the default
```

- The new input counts from the moment the service sees the change. What happened before stays
  with the old one, so changing it, even back and forth, counts nothing twice.
- A request that was running at that moment is left out, because both inputs may have it.
- Choose the input first, then restart the agent with the settings below. Until it sends, its
  usage is not counted.
- The choice covers the whole agent. `claude` includes Cowork, so with `traces` a Cowork
  session that sends nothing is not counted.
- An agent that [another package](adding-an-agent.md#as-a-package) reads uses `files` too, also
  while the package is turned off. If you remove the package, choose `traces` for its agent.
- With the receiver off, every agent is counted from its default input, whatever was chosen.

An agent is known by `service.name`. Claude Code, Codex, and Gemini CLI are also recognised by
the names of their own spans and events, so a different `service.name` does not make them a
second agent. GitHub Copilot CLI calls itself `github-copilot`, and is `copilot-cli` here.

stintd cannot notice everything. If your program runs Claude Code and also describes Claude's
requests in spans of its own, those have another agent name, and count as well. Leave one out
with `stintd config input set my-program off`.

## Claude Code

You rarely need this, because stintd reads Claude Code's files, which also have the project
and the outcome of each turn. The settings are from its
[documentation](https://code.claude.com/docs/en/monitoring-usage). Traces are a beta there.

```bash
stintd config input set claude traces

export CLAUDE_CODE_ENABLE_TELEMETRY=1
export CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1
export OTEL_TRACES_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4319
```

For log events, use `stintd config input set claude logs` and `OTEL_LOGS_EXPORTER=otlp` in
place of the second and third variable. Log events do not say when a turn ends, so there are
calls and tools, but no turns. Claude Code's own metrics cannot be used.

Traces cannot tell a cache write that lasts an hour from one that lasts five minutes: a span has
only the total. The two have different prices, so a call that wrote to the cache has its
tokens, all shown as `cache_write_5m`, but **no cost**. Log events have both numbers, so choose
`logs` if you want costs.

## Codex

You rarely need this, because stintd reads Codex's files, which also have the turns and the project. It helps
for sessions that Codex does not save, such as those with `--ephemeral`. But each agent has one input, so
then only what Codex sends is counted:

```bash
stintd config input set codex logs
```

Until stintd could read the files, `logs` was the default. What was received then stays as it is. From the
first thing that was received until the update, only logs count, even if the receiver was off for a part
of that time. After the update the files count, unless you choose `logs`.

In `~/.codex/config.toml`. Codex ignores this in the settings of a project. The settings are
from its [documentation](https://learn.chatgpt.com/docs/config-file/config-advanced).

```toml
[otel]
exporter = { otlp-http = { endpoint = "http://127.0.0.1:4319/v1/logs", protocol = "binary" } }
```

The documentation says that token counts are on `response.completed`, but not what they are
called. stintd has the names from [the source of Codex](https://github.com/openai/codex), so a
new version could change them. There are no turns.

## Gemini CLI

stintd reads Gemini CLI's session files, which have the turns, the tools, the project, and the model calls of the
conversation. They [leave out its helper calls](events.md#gemini-cli): web search and fetch, routing, compression, and
summaries. Without its telemetry, the tokens and costs of those calls are missing. With it, stintd adds only those calls.
Everything else in the telemetry is left out, because the session files have it already, so nothing is counted twice.

**This needs no receiver.** Gemini CLI writes its telemetry to a file on this computer, and stintd reads that file. So
Gemini CLI works as usual while stintd is not running.

`stintd init` offers to turn this on when it finds Gemini CLI. Before it asks, it shows why, which files and settings change,
and the command that undoes it. Enter means yes. A `.gemini` folder that only Antigravity uses does not count. Without
questions it changes nothing, unless you ask for it:

```bash
stintd init --non-interactive --mode local --gemini-telemetry on    # or off
```

It changes the `telemetry` block of `~/.gemini/settings.json`, or of `$GEMINI_CLI_HOME/.gemini/settings.json`:

```json
{
  "telemetry": {
    "enabled": true,
    "target": "local",
    "outfile": "$HOME/.gemini/stintd-telemetry.log",
    "logPrompts": false
  }
}
```

- Every other setting is kept, apart from `useCliAuth`, which would hold the telemetry back. The file as it was is beside
  it, in `settings.json.before-stintd`. A file with comments is not changed, because they would be lost. Then add the
  block yourself.
- If your telemetry already goes somewhere else, `stintd init` says where, and Enter leaves it alone. If it goes to stintd's
  receiver, the file takes its place.
- Gemini CLI reads its settings when it starts. Variables such as `GEMINI_TELEMETRY_ENABLED`, and the settings of a
  project, win over this file.
- **Leave `$HOME` as it is.** Gemini CLI puts your home folder there. If the folder in `outfile` does not exist, Gemini CLI
  0.74.1 ends at once and says nothing. Its container has the same settings but another home folder, and so can another
  computer. If you use `GEMINI_CLI_HOME`, `stintd init` has to write the whole path, which does not work in the container.

**What is in the file.** Only you can read it. `logPrompts` is off, so it has no replies, and prompts are not logged. But
Gemini CLI also writes down its own command line, with the prompt of `gemini -p "…"`, its system instructions, and what some
tools were asked, such as the words of a web search. stintd keeps none of that: only the session, the model, the times, and
the tokens of the helper calls.

**How big it gets.** One `gemini -p` adds about 0.2 MB, and an open session about 10 MB an hour, also when nobody
uses it. stintd reads the file every five minutes and empties it once the calls are saved. While a session has the file
open, stintd only gives the space back to the disk, so `ls` shows a larger size than `du`. That needs Linux, and a file system
such as ext4, XFS, Btrfs, or tmpfs. Elsewhere the file is emptied after the last session ends, or not at all. While stintd is
not running, the file grows.

So when stintd stops reading the file, it also turns this telemetry off, and says so: with `stintd service remove`, when you
disable the source `gemini-cli` or take away its folder, and when you choose another [input](#one-input-per-agent) for it.

**To undo it**, run this, or run `stintd init` again and say no:

```bash
stintd init --non-interactive --mode local --gemini-telemetry off    # --mode otlp if you send to a backend
```

If nothing else in the settings has changed since, you get back the same file. Otherwise only these settings go back to what
they were. The telemetry file is removed once it is read and no session has it open. By hand, remove the `telemetry` block,
or copy `settings.json.before-stintd` over `settings.json`.

What is added, by the `role` in the record `gemini_cli.api_response`:

| `role` | The call |
|---|---|
| `utility_tool` | Searches and fetches the web, or looks at a picture of a page |
| `utility_router` | Chooses a model, with `auto` |
| `utility_compressor`, `utility_state_snapshot_processor` | Shortens a long conversation |
| `utility_summarizer` | Makes a title, or shortens the output of a tool |
| `utility_loop_detector`, `utility_next_speaker`, `utility_edit_corrector`, `utility_autocomplete`, `utility_fast_ack_helper` | Other small checks and answers |
| `subagent`, with the `prompt_id` `conseca-policy-generation` or `conseca-policy-enforcement` | Checks whether a tool is safe |

- `main` and every other `subagent` are in the files. A role that is not in this table is left out too, because its calls could be
  in the files. Versions of Gemini CLI without `role` add nothing.
- The calls are in the session that made them, but in **no turn**. The record names a prompt, and the files do not
  have that name. The title of an older session is made when the next one starts, and counts there.
- **An attempt that failed and was made again is still missing.** Its record is the same as that of an answer that is in the
  file, and the event about the failure does not say which one it means.
- These calls count from the moment you turn this on. Nothing is added for earlier sessions.

You can also set it up with variables. The names are from its
[documentation](https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/telemetry.md). The roles are from [its
source](https://github.com/google-gemini/gemini-cli), version 0.74.1, so a new version could change them.

```bash
export GEMINI_TELEMETRY_ENABLED=true
export GEMINI_TELEMETRY_TARGET=local
export GEMINI_TELEMETRY_OUTFILE="$HOME/.gemini/stintd-telemetry.log"   # stintd reads no other name
export GEMINI_TELEMETRY_LOG_PROMPTS=false
```

To count only the telemetry, and not the session files, choose `logs`. Then there are no turns and no tools, but failed
attempts count. This does need the receiver:

```bash
stintd config set otlp-receiver on
stintd config input set gemini-cli logs
export GEMINI_TELEMETRY_ENABLED=true
export GEMINI_TELEMETRY_TARGET=local
export GEMINI_TELEMETRY_OTLP_PROTOCOL=http
export GEMINI_TELEMETRY_OTLP_ENDPOINT=http://127.0.0.1:4319
export GEMINI_TELEMETRY_LOG_PROMPTS=false
```

The default protocol is gRPC, which stintd does not have. Without the last line Gemini CLI
sends prompts to stintd, which drops them unless you turned content on. While nothing listens at that address, Gemini CLI
tries again for about eight seconds before it exits, and prints errors.

Until stintd could read the session files, `logs` was the default. What was received then stays as it is, by the same rule
as for [Codex](#codex).

## Your own scripts and other agents

These variables are part of
[OpenTelemetry](https://opentelemetry.io/docs/languages/sdk-configuration/otlp-exporter/) and
work with its SDKs:

```bash
export OTEL_SERVICE_NAME=my-agent
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4319
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
```

Without an SDK, one request is enough:

```bash
now=$(date +%s)
curl http://127.0.0.1:4319/v1/traces -H 'Content-Type: application/json' -d '{"resourceSpans": [{
  "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "my-agent"}}]},
  "scopeSpans": [{"spans": [{
    "traceId": "'$(openssl rand -hex 16)'", "spanId": "'$(openssl rand -hex 8)'", "name": "chat",
    "startTimeUnixNano": "'$((now - 2))'000000000", "endTimeUnixNano": "'$now'000000000",
    "attributes": [
      {"key": "gen_ai.operation.name", "value": {"stringValue": "chat"}},
      {"key": "gen_ai.request.model", "value": {"stringValue": "claude-sonnet-5-6"}},
      {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "1200"}},
      {"key": "gen_ai.usage.output_tokens", "value": {"intValue": "300"}}]}]}]}]}'
```

Frameworks and other agents work if they follow the GenAI conventions below. None of them has
been tried here, so check the first numbers.

## What is read

Names follow the [GenAI semantic
conventions](https://github.com/open-telemetry/semantic-conventions-genai) at `984cd33`, and
the older names `gen_ai.system` and `gen_ai.usage.cache_creation.input_tokens`.

| Span, by `gen_ai.operation.name` | Becomes |
|---|---|
| `chat`, `generate_content`, `text_completion`, `embeddings` | A model call |
| `execute_tool` | A tool call |
| `invoke_agent` | A turn. Its token counts repeat those of its calls and are not used |

- One trace is one turn. Its calls are in the session `gen_ai.conversation.id`, or
  `session.id`. Without either, each trace is a session, and its calls appear when its first
  span has ended, or after ten quiet minutes.
- When a library and the client below it both describe a request, the inner span counts.
- `gen_ai.usage.input_tokens` includes what the cache read and wrote, as the conventions say.
  Without the cache attributes all of it counts as plain input. Numbers that contradict each
  other are not used.
- The conventions do not say how long the cache keeps what was written. The total is shown as
  `cache_write_5m`, and there is no cost if the model has another price for an hour.
- Log records count if they are `gen_ai.client.inference.operation.details`, or one of the
  events of the agents above.
- Metrics count if they are the token histograms `gen_ai.client.token.usage` or
  `gen_ai.client.inference.operation.input_tokens` and `.output_tokens`. Set
  `OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE=delta`, because running totals cannot be
  split into requests. They have no session, no turn, and no price, because they do not say
  what the cache read. Input and output may come in separate requests, which count as one. If
  only one of them comes, it counts once the agent has sent no metrics for ten minutes. If the
  other comes after that, it is added. Embeddings have no output and do not wait.
- What the sender leaves out stays unknown. There is no project.

## Privacy and limits

- Only the names and numbers above are kept. Prompts, replies, and tool data are dropped
  before anything is saved, unless `stintd config set content` allows them. Then they are
  masked first. The account, email address, and error texts that some agents send are never
  kept.
- Requests from another computer, from a web page, or with a `Host` that is not this computer
  are refused. Without [a token](#a-token), **any program and any user of this computer can send**,
  and on a computer you share, someone else could add made-up usage. They cannot read anything
  back.
- A request can be 8 MB, also after decompression. Larger, damaged, or unknown ones are
  refused with a reason. When requests that are still arriving take 32 MB together, stintd asks
  the sender to try again. Each address takes 32 connections at once.
- What arrives is saved in `~/.local/state/stintd/otlp`, readable only by you, before stintd
  answers. It is removed a day later. At 256 MB, stintd asks the sender to try again later.
