# Agents

stintd watches coding agents on this machine and sends their usage to backends
the user runs. Read [CONTRIBUTING.md](CONTRIBUTING.md) before a change. Hard-to-reverse
choices are in [docs/decisions](docs/decisions/README.md). Do not rewrite an old
decision; add a new one that replaces it.

## Goals

In this order, from [decision 1](docs/decisions/0001-build-and-contribute.md) and
the [README](README.md):

1. **Live session state.** Show what each agent on this machine is doing.
   Checked by the tests, `stintd status`, and `python3 canary/agents.py`
   ([CONTRIBUTING.md](CONTRIBUTING.md#the-canary), [design](docs/design.md#live-state)).
2. **Reliable export.** Send traces and metrics over OTLP to the user's own
   Tempo and Prometheus. Stopping the service or the backend loses and
   duplicates nothing ([roadmap](docs/roadmap.md)). Checked by the tests,
   `stintd doctor`, and `python3 canary/backends.py`.
3. **Coverage of less common agents.** Read agents whose files are local and
   often undocumented ([roadmap](docs/roadmap.md)). Checked by the tests and
   the canary. Made-up fixtures cannot notice that an agent has changed
   ([CONTRIBUTING.md](CONTRIBUTING.md#the-canary)).
4. **Private by default.** A new install sends activity data only
   ([decision 3](docs/decisions/0003-content-off-by-default.md)). Checked by
   `tests/test_content.py`, `tests/test_sync.py`, and `tests/test_project.py`.
   See [SECURITY.md](SECURITY.md).

The Omarchy bar plugin and the settings app come later
([decision 5](docs/decisions/0005-omarchy-first.md), [roadmap](docs/roadmap.md)).

## Tests and fixtures

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

CI runs that suite on Ubuntu 24.04, amd64 and arm64, Python 3.11 and 3.14
([.github/workflows/test.yml](.github/workflows/test.yml)). The `proto` job
compares the encoder with the official definitions
([decision 9](docs/decisions/0009-otlp-json-convert-when-sending.md)). The
`panel` job typechecks and tests the Grafana panel.

A parser is correct when it turns `tests/fixtures/claude` and
`tests/fixtures/antigravity-acp` into each `expected.jsonl`, byte for byte
([events](docs/events.md)). `tests/test_claude_transcript.py` and
`tests/test_antigravity_acp.py` check that. To change a parser, change
`tests/make_fixtures.py` too, then regenerate and read the difference:

```bash
PYTHONPATH=src python3 tests/make_fixtures.py
```

A test module that uses stintd starts with `import isolated`.
`tests/test_isolated.py` checks that.

## Principles

When two designs both work, these settle the choice. Follow the linked text.

- An unknown value stays unknown. `null` is never replaced by zero or a guess
  ([events](docs/events.md), [CONTRIBUTING.md](CONTRIBUTING.md)).
- Usage is never lost or counted twice. Each agent has one authoritative input.
  An event is recorded once per agent, type, and id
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
- stintd reads agent files and databases. It does not write them
  ([SECURITY.md](SECURITY.md), [design](docs/design.md)).
- Never include real agent data, tokens, or passwords in a test, issue, pull
  request, or security report. Write a made-up example with the same shape
  ([CONTRIBUTING.md](CONTRIBUTING.md), [SECURITY.md](SECURITY.md)).
- Copied code is listed in [THIRD_PARTY.md](THIRD_PARTY.md)
  ([decision 1](docs/decisions/0001-build-and-contribute.md)).

See also [docs/design.md](docs/design.md) and [docs/events.md](docs/events.md).
