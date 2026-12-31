# The Blood experiment

**Question:** does writing part of stintd in [Blood](https://blood-lang.org/) make
it meaningfully lighter than Python, once better design is accounted for?

**Status:** the start gate [failed](../blood/LOG.md) on 2026-12-31 with Blood 0.0.28, so no slice
has started. The thresholds below are fixed before anything is
measured. A later change to them must say why.

## Why Python comes first

Blood was reviewed on 2026-12-24 from its source at
[`3287b36`](https://github.com/anomalyco/blood/tree/3287b36623bc4a24c35f37cb15ad36eadc35b1fa).
Nothing was run. It is pre-1.0, its public repository was under two weeks old, and
its open issues included memory being freed while C code still read it
([#717](https://github.com/anomalyco/blood/issues/717)). The app should not have to
wait for that.

## What gets written

1. **Slice 1:** the Claude Code parser as a command. Transcript in, events and OTLP
   JSON out. It has the hardest logic and needs no network or database.
2. **Slice 2:** a Claude-only service with file watching and an outbox, run beside
   the real one and sending to a fake collector.

## Separating language from design

| | Original design | New design |
|---|---|---|
| Python | A | B |
| Blood | C | D |

A to B is what design gains. A to C and B to D are what the language gains. A to D
mixes them and is never published alone.

"Original" is the set of separate Python scripts stintd grew out of. The parts
needed to reproduce A will be published here with the harness.

## Same output first

Both versions read the same made-up transcripts and must produce the same JSON.
Then both are fuzzed with the same seeds. Speed is not measured until they match.

## Measurements

Idle CPU, wakeups, memory (PSS plus swap), cold start, backfill speed, peak memory,
delay from event to export, install size, code size, build time, and defects.

- Pin every version and the CPU cores, and randomise the order.
- Run at least 30 times. Publish the median, the spread, and every raw sample.
- Report ARM64 and x86-64 separately.
- Label each number as measured here or claimed by a project.

## Rules

**Start** if Blood installs from a verified archive and its own tests pass on the
ARM64 test machine within one day.

**Replace Python** only if all of these hold:

1. No output differences over one million generated rows.
2. Fourteen days beside the real service with no crash, loss, or duplicate, and
   less than 5% memory growth.
3. Kill, restart, and backend-outage tests pass.
4. At least 30% less CPU or memory than **B**.
5. Reading an agent's database while the agent writes to it is shown to be safe.
6. No reliance on Blood's unaudited TLS.
7. Two upgrades of Blood in a row each take under half a day.
8. No open correctness bug affects code stintd uses.

**Stop** at a compiler bug with no workaround, or when the time box ends. Set the
time box before starting slice 1.

Results are published either way, including failed runs.
