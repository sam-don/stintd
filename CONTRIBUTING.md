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
