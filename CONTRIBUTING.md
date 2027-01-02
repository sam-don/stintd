# Contributing

Goals, how they are checked, and the principles that settle trade-offs are in
[AGENTS.md](AGENTS.md).

Open an issue before a large change, so nobody does work that cannot be merged.

Run the tests with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

- **Never include real agent data** in a test, issue, or pull request. Transcripts
  hold prompts, file contents, paths, and sometimes passwords. Write a made-up
  example with the same shape.
- A test module that uses stintd starts with `import isolated`, which points every folder
  at an empty one, so no test reads your own sessions or history.
- The snippets in [docs/hooks.md](docs/hooks.md) come from an agent's official documentation. `tests/test_hook.py`
  runs each of them with made-up input, and `canary/hooks.py` in the real agents. When you change one, run
  both. To test a newer agent, change its version in the docs and in
  `canary/pinned/<command>/package.json`, and run `npm install --package-lock-only --ignore-scripts` there.
- To add an agent, follow [Adding an agent](docs/adding-an-agent.md).
- To change the Claude, Codex, Copilot CLI, Gemini CLI, Antigravity ACP, or Grok Build SDK parser, change
  `tests/make_fixtures.py` too, run it, and check how `expected.jsonl` changed.
  For Antigravity CLI, Grok CLI, the desktop apps, OpenCode, and Cowork, change the
  made-up data in `tests/test_agents.py`, `tests/test_apps.py`, and
  `tests/test_opencode_cowork.py`.
- The daemon uses only Python's standard library.
- An unknown value from an agent is shown as unknown, never guessed.
- Write commit messages as [Conventional Commits](https://www.conventionalcommits.org), for
  example `fix: keep metrics flowing after a restart`.
- If you copy code, add its source and licence to `THIRD_PARTY.md`.
- Record a choice that would be hard to reverse in `docs/decisions/`.

## Merging pull requests

Pull requests are merged one at a time. After each merge, the next one is updated with `main`
and tested again before it merges. GitHub checks each pull request only against `main`, not
against other open ones, so two that pass alone can still break each other.

These checks must pass:

- `test (ubuntu-24.04, 3.11)`
- `test (ubuntu-24.04, 3.14)`
- `test (ubuntu-24.04-arm, 3.11)`
- `test (ubuntu-24.04-arm, 3.14)`
- `proto`
- `panel`

The canary is not required, because it runs only on pull requests that change certain paths.

The `macos` checks are not required until stintd supports macOS ([issue 20](https://github.com/Sam-Don/stintd/issues/20)).
They are red when [`canary/macos_probe.py`](canary/macos_probe.py) finds that the system does not do what the design takes
for granted, or when a test fails there. A test of something that only Linux has, or that stintd does not have on macOS yet,
is skipped there by name, with a reason.

The planted faults report is not required either, and a missed fault never fails it. When it is red,
it planted nothing: see [Planted faults](#planted-faults).

## Planted faults

Passing tests do not show that the tests would notice a mistake. `tools/plant_faults.py`
changes one line at a time in a copy of the code, such as `<` to `<=`, and lists the changes
that no test noticed. It never changes your working tree. Run it on a commit or on uncommitted
work:

```bash
python3 tools/plant_faults.py --base origin/main              # the lines your branch changed
python3 tools/plant_faults.py src/stintd/pricing.py           # anywhere in one file
python3 tools/plant_faults.py --fault 1a2b3c4d5e              # one fault again, by its id
```

- The unchanged code is tested first. If that fails, or the time runs out before the first fault, nothing is
  planted and the exit code is 1. Missed faults leave it at 0.
- Every fault runs the whole test suite, stopping at the first failure. By default it tries 10
  faults, one at a time, for at most 10 minutes. See `--max-faults`, `--jobs`, and `--budget`.
- The same code and `--seed` always give the same faults. A slow computer may not reach all of
  them, and the report says how many it did not try.
- Without file names it covers delivery (`otlp`, `otlp_proto`, `sender`, `store`, `sync`),
  masking (`mask`, `events`), pricing (`pricing`), the parsers, the receiver (`inputs`, `receiver`,
  `gemini_telemetry`), hooks (`hook`), and the installed service (`installing`, `systemd`). Add a new parser to
  `TARGETS` in the script.
- For each missed fault, add a test that fails with the changed line. If the change makes no
  difference that matters, add its id to `tools/harmless_faults.json` with a reason:

  ```json
  {"1a2b3c4d5e": {"file": "src/stintd/pricing.py", "reason": "Only changes a log message."}}
  ```

  An id stays the same until that line changes, or the name of its function, class, or file.
  If the function has several identical lines, adding or removing one can change it too.

On a pull request that touches `src/stintd`, GitHub runs this on the changed lines and puts the
report in the summary of the `faults` workflow, with the result as an annotation. To repeat it, run
`python3 tools/plant_faults.py --base origin/main --max-faults 20`. The check is red only when no fault
could be tried or the script stopped on a mistake, such as a harmless mark without a reason. The workflow
run stays green even then, so look at the check and not at the list of runs. It blocks nothing, because the
ruleset of `main` does not require it, but there is no report until it is fixed. The log of the step says
what failed.

## Updating bundled prices

Bundled prices come from the makers' own pages. Other datasets only check them.

1. Run `python3 tools/check_prices.py`, then open the maker's page for each difference.
   The check fails only when both datasets disagree with a bundled price, or when both
   list a model newer than the newest bundled model in that family. Older, variant, and
   alias names are notices.
2. For a real price change, keep the old rates and add a dated `changes` item. Overwrite
   only to correct a mistake.
3. For a new model, add every published bucket and leave unpublished ones out.
4. Update `checked` and run the tests.
5. Link the maker's page in the pull request, and note when `stintd usage` will change
   for past calls.

The service never downloads prices.

## The canary

The tests use made-up files, so they cannot notice that an agent or a backend has changed.
The [canary](canary) can. It runs every day on GitHub with the newest versions, except for the hooks, and
needs no account:

```bash
python3 canary/agents.py              # every agent CLI that is installed
python3 canary/hooks.py               # the snippets in docs/hooks.md, in every agent that is installed
python3 canary/backends.py            # the versions in the Compose example
python3 canary/backends.py --latest   # the newest releases
python3 canary/backends.py --protobuf # protobuf and gzip, not plain JSON
python3 canary/recipes.py jaeger      # or collector, or victoria; also takes --latest
```

- `agents.py` runs the real CLIs in an empty home folder against a fake model, and checks the
  turn, tokens, tool, project folder and live state that stintd reads. The live state of Gemini CLI comes from
  its snippet in [docs/hooks.md](docs/hooks.md), because its files do not say it. For Gemini CLI it also checks that
  the telemetry still marks the calls in the files as `main`, and that stintd can read such records, but not which
  marks the calls have that are in no file.
- `hooks.py` puts each snippet in an empty home folder, and checks what the hooks say, in which order, for
  which process, and what `stintd status` shows while the agent waits for a permission. It uses pinned
  versions, so that it fails when a snippet is wrong and not when an agent is new. It also fails when an agent
  connects to another computer. To run the pinned versions, without installing them for yourself:

  ```bash
  python3 canary/hooks.py --install /tmp/agents
  python3 canary/hooks.py --bin /tmp/agents            # or only some: codex, gemini-cli, copilot-cli, claude, qwen-code
  ```

  A fake model cannot show what an account changes, such as rules of a company or a model that decides about
  permissions. To skip an agent on GitHub, add its name to the repository variable `HOOKS_SKIP`, with
  commas and no spaces between names, such as `codex,claude`.
- `backends.py` needs Docker. It sends a made-up turn, runs every dashboard query, and opens
  every dashboard in Chrome or Chromium.
- `recipes.py` needs Docker too. It sends the same turn to the OpenTelemetry Collector, Jaeger,
  or VictoriaMetrics with VictoriaTraces, and reads it back. It uses the settings in
  [docs/backends.md](docs/backends.md), so change both together.
- **Not covered on GitHub:** Grok Build CLI 2, which only people with an account can download.
  Run `agents.py grok` on a computer that has it.
- **Hosted backends are not covered,** because the canary uses no accounts. Their recipes are
  marked "from documentation".
- **Not covered at all:** Grok Build's SDK, which only works with an account, the desktop apps, sessions
  that wait for a question, subagents, and newer Codex models, which get one tool that runs code.
