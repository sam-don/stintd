# Contributing

Open an issue before a large change, so nobody does work that cannot be merged.

Run the tests with:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```

- **Never include real agent data** in a test, issue, or pull request. Transcripts
  hold prompts, file contents, paths, and sometimes passwords. Write a made-up
  example with the same shape.
- To change a parser, change `tests/make_fixtures.py` too, run it, and check how
  `expected.jsonl` changed.
- The daemon uses only Python's standard library.
- An unknown value from an agent is shown as unknown, never guessed.
- Write commit messages as [Conventional Commits](https://www.conventionalcommits.org), for
  example `fix: keep metrics flowing after a restart`.
- If you copy code, add its source and licence to `THIRD_PARTY.md`.
- Record a choice that would be hard to reverse in `docs/decisions/`.

## The canary

The tests use made-up files, so they cannot notice that an agent or a backend has changed.
The [canary](canary) can. It runs every day on GitHub with the newest versions, and needs no
account:

```bash
python3 canary/agents.py              # every agent CLI that is installed
python3 canary/backends.py            # the versions in the Compose example
python3 canary/backends.py --latest   # the newest releases
```

- `agents.py` runs the real CLIs in an empty home folder against a fake model, and checks the
  turn, tokens, tool, project folder and live state that stintd reads.
- `backends.py` needs Docker. It sends a made-up turn, runs every dashboard query, and opens
  every dashboard in Chrome or Chromium.
- **Not covered on GitHub:** Grok Build CLI 2, which only people with an account can download.
  Run `agents.py grok` on a computer that has it.
- **Not covered at all:** the desktop apps, sessions that wait for a permission or a question,
  and subagents.
