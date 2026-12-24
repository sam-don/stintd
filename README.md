# stintd

Watch your coding agents live, and send their usage to your own Tempo and
Prometheus.

> **Pre-alpha.** Today stintd does one thing: `stintd status` shows running
> Claude Code sessions on Linux. Everything else on this page is planned.

```console
$ stintd status
AGENT   STATE                 FOR  PROJECT
claude  blocked (permission)  2m   website
claude  working               14s  api
```

`stintd status --json` prints the same for scripts.

## Try it

It needs Linux and Python 3.11 or newer, and has no other dependencies.

```bash
git clone https://github.com/sam-don/stintd
cd stintd
PYTHONPATH=src python3 -m stintd status
```

It reads files Claude Code writes on your machine. It sends nothing anywhere.

## Where it is going

- **One small service** that reads several coding agents' local files, starting
  with Claude Code and OpenCode.
- **Traces and metrics** over OTLP to backends you run, with Grafana dashboards.
- **A live view** in the [Omarchy](https://omarchy.org) bar, then other desktops.
- **A settings app**, so nobody has to edit a config file.
- **Private by default.** Prompts, replies, and tool content stay on your machine
  unless you turn them on.

See the [design](docs/design.md), the [roadmap](docs/roadmap.md), and the
[decisions](docs/decisions/) behind them.

## The Blood experiment

stintd is written in Python. One part will also be written in
[Blood](https://blood-lang.org/), a very new language, and measured against it in
public. The [rules](docs/blood-experiment.md) are written before the results.

## Licence

[MIT](LICENSE). Borrowed code is listed in [THIRD_PARTY.md](THIRD_PARTY.md).
