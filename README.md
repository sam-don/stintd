# stintd

Watch your coding agents live, and send their usage to your own Tempo and
Prometheus.

> **Pre-alpha.** Today stintd reads Claude Code, Claude Desktop, OpenAI Codex, GitHub Copilot CLI, Gemini CLI, OpenCode 2, and the
> CLI and desktop app of both Antigravity and Grok Build. It also reads Antigravity
> sessions that T3 Code runs, and local agents that T3 Code and other programs run with
> Grok Build's SDK. Grok Build was called Cursor before. The Grok CLI must be version 2:
> xAI's public installer still gives version 1, which stintd cannot read. stintd
> reads sessions on Linux and sends them to Tempo and Prometheus, with [dashboards](https://github.com/sam-don/stintd/tree/main/grafana) for Grafana. The apps
> described below are planned.

![stintd Overview dashboard in Grafana](https://raw.githubusercontent.com/sam-don/stintd/main/docs/overview.png)

```console
$ stintd status
AGENT   STATE                 FOR  PROJECT
claude  blocked (permission)  2m   website
claude  working               14s  api
```

`blocked` means the agent waits for you. Codex and the Grok CLI do not write down that they wait for a
permission, so that shows as `working`. For Codex, a [hook](https://github.com/sam-don/stintd/blob/main/docs/hooks.md#codex) can add it.

An agent that runs in herdr or T3 Code is still listed as itself. An
`ORCHESTRATOR` column then says which of the two runs it, and `stintd status --json` always
does.

`stintd watch` keeps the same sessions on screen and updates as they start, wait, and
finish. It uses the service when that is running, and reads the agents itself when it
is not. `--compact` fits a narrow pane, and a narrow terminal uses that layout anyway.
`--refresh SECONDS` sets how often the dashboard redraws and, without the service, how
often it looks at the agents. The interval must be from 0.1 to 3600 seconds. `--once`
prints one snapshot and exits. Press `q` or Ctrl-C to leave.

An agent whose files do not say what it is doing, such as Gemini CLI, or a script, can say it from its own
hooks. It is then listed like the others, and is gone when its process ends:

```bash
stintd hook --agent gemini-cli --state working --stdin --pid $PPID
```

[Hooks](https://github.com/sam-don/stintd/blob/main/docs/hooks.md) has the settings to paste for each agent.

The cost shown for today is the known API price. Calls whose price is not known are
left out of that figure, so it can be lower than the full cost. Without the service,
usage comes from the last saved totals and is marked as saved usage. If nothing is
saved for today, usage is unknown.

```console
$ stintd usage
AGENT   MODEL                      CALLS  INPUT  CACHE READ  CACHE WRITE  OUTPUT  API PRICE
claude  claude-haiku-4-5-20251001      2      7           0          400       4      $0.00
claude  claude-haiku-5-5               3  2,500     100,000            0     250      $0.03
claude  claude-opus-5-6                8    138       7,300          500     159      $0.01
claude  made-up-model                  1      7           0            0       3    unknown
```

The price is what the same tokens would cost on the public API, or the price in
your own `prices.json`, not what you pay on a subscription. For Grok it is a rougher
guess, because Grok records tokens per turn.
`stintd usage --by day,project` groups the same totals by local day, project, agent,
or model. `stintd sessions` lists saved sessions, and `stintd show SESSION` shows one
session's turns. These reports read the local database and do not write it. If the
service is stopped or still indexing, they also read sessions the database does not
yet reflect. `--project` matches a folder name, or an exact path when the value
contains `/`. `--since` and `--until` take `today`, `7d`, or `YYYY-MM-DD`; `--until`
includes that whole day.

`stintd events FILE` prints what happened in a transcript, without
prompts or tool data unless you add `--content`. Without `--content`, `project` is
also left out, so a pasted line does not gain a home path. `status`, `usage`,
`sessions`, and `show` take `--json`. `usage`, `sessions`, and `show` also take `--csv`.

To price a local or routed model:

```bash
stintd prices set ollama/qwen3:8b --free
stintd prices set us.anthropic.claude-opus-5-6 --like claude-opus-5-6 --times 1.1
stintd prices alias my-endpoint claude-opus-5-6
stintd prices show ollama/qwen3:8b
```

A user's entry replaces the whole bundled entry. An explicit `0` is free. A missing
rate stays unknown. New prices apply only to calls saved after the change.
Local reports keep the saved cost of calls. Sessions read directly from transcripts,
because the database does not yet reflect them, use the current prices.

## Try it

It needs Linux and Python 3.11 or newer, and has no other dependencies.

```bash
uvx stintd status
```

It reads files the agents write on your machine, and sends nothing until you give it
an address.

## Set it up

```bash
uv tool install stintd
stintd init
```

`stintd init` shows which agents it found, asks whether to keep everything on this
computer or send it to a backend, and asks what may be sent. Content and project names
stay off unless you turn them on, and it shows where they would go first. Then it saves
the settings, runs the checks of `stintd doctor`, and offers to start the service. It also asks
whether other programs may send their [own telemetry](https://github.com/sam-don/stintd/blob/main/docs/receiver.md) to stintd, which is off unless you say yes.

If you use Gemini CLI, it offers to turn on [its telemetry](https://github.com/sam-don/stintd/blob/main/docs/receiver.md#gemini-cli), to a file on this computer, because Gemini CLI's
session files leave out its helper calls, such as web searches. Before it asks, it shows which files change, and the command that undoes it.

It knows the addresses of the [Compose example](https://github.com/sam-don/stintd/tree/main/examples/compose), an OpenTelemetry Collector on this
computer, and Grafana Cloud. You can also give your own. Nothing is written until the end,
so Ctrl-C before that changes nothing. Run it again to change something: Enter keeps what
is saved.

In a script, give the answers as options. Tokens are read from standard input, never from
an option:

```bash
stintd init --non-interactive --mode local
stintd init --non-interactive --mode otlp --preset compose --install-service
stintd init --non-interactive --mode otlp --preset grafana-cloud \
  --region prod-us-east-0 --instance-id 123456 < token.txt
stintd init --non-interactive --mode otlp --preset custom \
  --traces-url https://otlp.example.com/v1/traces --traces-encoding protobuf
```

It fails if something is missing, and exits with an error if a check fails after saving.
To stop sending, `--mode local` also needs `--clear-backend`. Saved passwords and headers
stay in `credentials.json`, and are used only with their own server.

## Send to your own backends

`stintd init` does this for you. These are the separate commands.

No backends yet? The [Compose example](https://github.com/sam-don/stintd/tree/main/examples/compose) starts Tempo, Prometheus and
Grafana with the dashboards on your computer.

```bash
uv tool install stintd
stintd config set traces-url http://localhost:4318/v1/traces
stintd config set metrics-url http://localhost:9090/api/v1/otlp/v1/metrics
stintd service install
```

The service starts at every login and sleeps until something happens. `stintd sync`
sends once instead, and `stintd run` stays in the foreground. If a backend needs a token
or a password, use `stintd config login traces`, with `--user NAME` for a password.

JSON is the default. A backend that wants protobuf, gzip, a custom header, or a private
certificate authority can be set for traces and metrics separately:

```bash
stintd config set metrics-encoding protobuf
stintd config set traces-compression gzip
stintd config header set traces x-honeycomb-team
stintd config header set traces x-scope-orgid --public team-a
stintd config set traces-ca-file /etc/ssl/homelab-ca.pem
```

Header values are secret unless you pass `--public`. They are read from a prompt or
standard input, kept for the configured server, and never logged. Certificates and
host names are always verified.

[Backends](https://github.com/sam-don/stintd/blob/main/docs/backends.md) has the commands for the OpenTelemetry Collector,
Grafana Cloud, Jaeger, Honeycomb, VictoriaMetrics, VictoriaTraces, SigNoz and ClickHouse.

If something does not arrive, `stintd doctor` checks each step and says what to fix:

```console
$ stintd doctor
Agents
  ok    claude         last change 2m ago
  off   claude cowork  not found
  ok    antigravity    last change 1d ago
  off   grok           not found
  off   grok sdk       not found
  off   opencode       not found

Service
  ok    service        running
  ok    saved          1,204 events, 0 spans waiting

Sending
  ok    traces         http://localhost:4318/v1/traces works, last sent 2m ago
  fail  metrics        http://localhost:9090/v1/metrics: HTTP 404 Not Found
                       The server is there, but not at this path. For Prometheus the path is /api/v1/otlp/v1/metrics, and it needs --web.enable-otlp-receiver.
```

By default it sends models, tokens, prices, times, tool names, ids, and the name of your
computer, never titles, prompts, replies, tool data, or project paths. To include content
in traces, run `stintd config set content no_tool_content` (titles, prompts, and replies)
or `stintd config set content full` (also tool inputs and results). Secrets are masked
before anything leaves the machine, though masking is never perfect. To include a
project, run `stintd config set project-path folder` (the folder name) or
`stintd config set project-path full` (also the full path). The default is `none`.
Content, if you turn it on, can still contain paths. Local logs and the live feed can
contain paths too. A Bedrock ARN used as a model name can contain an AWS account id. stintd exports
the reported model name even in `metadata_only`, and a pricing alias does not hide it.
The first run sends past sessions as traces. Metrics count from then
on. Prometheus needs `--web.enable-otlp-receiver`.

## Choose what to read

Each agent has a source id, such as `claude` or `grok`. By default stintd reads the usual
folder, which `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `COPILOT_HOME`, `GEMINI_CLI_HOME`, `GROK_HOME`, `T3CODE_HOME`, and the XDG variables can move. To also
read another profile:

```bash
stintd config source add-dir claude ~/.claude-work
stintd config source list
```

`set-dirs` replaces the list. Leave out `default` to ignore the usual folder. A folder is
read once, even through a symlink. The same event is counted once, whichever profile it
came from. `stintd config source disable grok` stops reading that agent and keeps what was
already saved or is waiting to be sent.

An agent that stintd cannot read, or a script, can send its own OpenTelemetry data instead:

```bash
stintd config set otlp-receiver on
```

[Receiving telemetry](https://github.com/sam-don/stintd/blob/main/docs/receiver.md) has the settings for Gemini CLI, Codex, Claude Code, and scripts.
Only programs on this computer can send, and no request counts twice.
On a computer you share, `stintd config otlp-receiver token set` makes a token that they must send.

Use a different host name on each computer, or their totals will be mixed:

```bash
stintd config set host-name work-laptop
stintd config resource set deployment.environment.name home
```

Prometheus puts extra attributes on `target_info` unless you join that series or set
`promote_resource_attributes`. Names that become the same Prometheus label as a
protected attribute, such as `host_name` or `stintd_project_path`, are refused.
A broken `config.json`, `credentials.json`, or `prices.json` stops the service
from starting. While it is running, a broken file keeps the last good settings.

Put your own prices in `prices.json` in the settings folder. A broken file stops the
service from starting. While it is running, a broken file keeps the last good prices.
Deleting the file returns to the bundled prices within five minutes.

## Where it is going

- **One small service** that reads several coding agents' local files, starting
  with Claude, Codex, Gemini CLI, Antigravity, Grok, and OpenCode.
- **Traces and metrics** over OTLP to backends you run, with [Grafana dashboards](https://github.com/sam-don/stintd/tree/main/grafana).
- **A live view** in the [Omarchy](https://omarchy.org) bar, then other desktops.
- **A settings app**, so nobody has to edit a config file.
- **Private by default.** Prompts, replies, and tool content stay on your machine
  unless you turn them on.

See the [design](https://github.com/sam-don/stintd/blob/main/docs/design.md), the [event format](https://github.com/sam-don/stintd/blob/main/docs/events.md), how to [add an agent](https://github.com/sam-don/stintd/blob/main/docs/adding-an-agent.md), the [roadmap](https://github.com/sam-don/stintd/blob/main/docs/roadmap.md), and the
[decisions](https://github.com/sam-don/stintd/tree/main/docs/decisions) behind them.

## Licence

[MIT](https://github.com/sam-don/stintd/blob/main/LICENSE). Borrowed code is listed in [THIRD_PARTY.md](https://github.com/sam-don/stintd/blob/main/THIRD_PARTY.md).
