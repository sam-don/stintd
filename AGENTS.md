# Agents

stintd watches coding agents on this machine and sends their usage to backends
the user runs. Read [CONTRIBUTING.md](CONTRIBUTING.md) before a change. Hard-to-reverse
choices are in [docs/decisions](docs/decisions/README.md). Do not rewrite an old
decision; add a new one that replaces it.

Private by default limits every other goal. It is never traded for export or
coverage. Once a backend is set, the default sends activity data only
([decision 3](docs/decisions/0003-content-off-by-default.md),
[design](docs/design.md#privacy), [SECURITY.md](SECURITY.md)).

## Goals

stintd combines three things, from
[decision 1](docs/decisions/0001-build-and-contribute.md):

1. **Live session state.** Show what each agent on this machine is doing.
   Checked by `tests/test_live.py`, `tests/test_status.py`, and
   `python3 canary/agents.py`, and for the snippets in [docs/hooks.md](docs/hooks.md) `python3 canary/hooks.py`
   ([design](docs/design.md#live-state), [CONTRIBUTING.md](CONTRIBUTING.md#the-canary)).
2. **Reliable export.** Send traces and metrics over OTLP to the user's own
   Tempo and Prometheus. Stopping the service or the backend loses and
   duplicates nothing ([roadmap](docs/roadmap.md)). Checked by
   `tests/test_sync.py`, `tests/test_service.py`, `stintd doctor`, and
   `python3 canary/backends.py`.
3. **Coverage of less common agents.** Read agents whose files are local and
   often undocumented ([roadmap](docs/roadmap.md)). Checked by the tests and
   the canary. Made-up files cannot notice that an agent has changed
   ([CONTRIBUTING.md](CONTRIBUTING.md#the-canary)).

The canary does not cover Grok Build's SDK, the desktop apps, sessions that wait for a question,
subagents, or newer Codex models, which get one tool that runs code. Only `canary/hooks.py` covers
sessions that wait for a permission. Run `python3 canary/agents.py grok` locally for Grok CLI 2
([CONTRIBUTING.md](CONTRIBUTING.md#the-canary)).

The first live view is an Omarchy bar plugin, kept in its own repository
(`omarchy-stintd`). The settings app, other desktops and macOS come later
([decision 5](docs/decisions/0005-omarchy-first.md), [roadmap](docs/roadmap.md)).

## Tests and fixtures

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

For the Claude, Codex, Copilot CLI, Gemini CLI, Antigravity ACP, and Grok Build SDK parsers, change
`tests/make_fixtures.py` and regenerate `expected.jsonl`:

```bash
PYTHONPATH=src python3 tests/make_fixtures.py
```

For Antigravity CLI, Grok CLI, the desktop apps, OpenCode, and Cowork, change the
made-up data in `tests/test_agents.py`, `tests/test_apps.py`, and
`tests/test_opencode_cowork.py`. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Principles

Always follow these. They also settle trade-offs. Follow the linked text.

- An unknown value stays unknown. `null` is never replaced by zero or a guess
  ([events](docs/events.md), [CONTRIBUTING.md](CONTRIBUTING.md)).
- Usage is never lost or counted twice. Each agent has one authoritative input. Only calls that its files never have may
  be added from another ([decision 20](docs/decisions/0020-gemini-cli-from-its-files.md)).
  An event is recorded once per agent, type, and id. Any drop must be
  deliberate, counted and reported
  ([design](docs/design.md), [decision 6](docs/decisions/0006-metrics-are-running-totals.md),
  [decision 7](docs/decisions/0007-several-directories-and-one-identity.md)).
- Content stays on the machine by default. Secrets are masked in every mode;
  masking is never perfect
  ([decision 3](docs/decisions/0003-content-off-by-default.md),
  [design](docs/design.md#privacy)). Project export follows
  [decision 8](docs/decisions/0008-local-history-and-project-privacy.md).
- The daemon is Python and uses only the standard library
  ([decision 2](docs/decisions/0002-python-first.md)). `pyproject.toml` sets
  `dependencies = []`.
- A cost is fixed when the call is saved. A missing rate stays unknown
  ([decision 10](docs/decisions/0010-cost-fixed-when-saved.md)).
- stintd reads agent files and databases. It does not write them. The one exception is Gemini CLI's telemetry, with the
  user's permission: the `telemetry` block of its settings, and the file it then writes for stintd ([decision 20](docs/decisions/0020-gemini-cli-from-its-files.md))
  ([SECURITY.md](SECURITY.md), [design](docs/design.md)).
- Never include real agent data, tokens, or passwords in a test, issue, pull
  request, or security report. Write a made-up example with the same shape
  ([CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md)).
- Copy only code with a compatible licence, and add its source and licence to
  [THIRD_PARTY.md](THIRD_PARTY.md)
  ([decision 1](docs/decisions/0001-build-and-contribute.md),
  [CONTRIBUTING.md](CONTRIBUTING.md)).
