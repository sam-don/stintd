# Blood experiment log

Times are AEDT (UTC+11) on the ARM64 test machine. The plan is
[docs/blood-experiment.md](../docs/blood-experiment.md).

## Time box

Set 2026-12-31 21:09, before slice 1 started: the start gate and slice 1 end at
**2027-01-01 01:15 AEDT**.

## Log

### 21:09 Machine and tools

| | |
|---|---|
| CPU | Apple M2 Pro, 4 efficiency cores (0-3) and 8 performance cores (4-11) |
| Memory | 15.4 GB, about 4 GB available |
| System | Omarchy (Arch Linux ARM), kernel 7.3.0-22-1-ARCH, aarch64, `/bin/sh` is bash |
| Toolchain Blood needs | Clang 16 or newer; this machine has clang 23.1.7 |
| Also present | gcc 16.1.1, Python 3.14.10, gh 2.108.0 |

### 21:09 Archive downloaded and verified

- Release: [`v0.0.28`](https://github.com/anomalyco/blood/releases/tag/v0.0.28), the latest tag,
  published 2026-12-30, commit `c3b7430d145ebedb7248e0b92a86780d14c8c211`. This is newer than the
  commit the plan reviewed (`3287b36`).
- Archive: `blood-0.0.28-linux-arm64.tar.gz`, 147,749,385 bytes, SHA-256
  `657610f36a2c0b04148a651f2f1308f58ef304e11f2991a4b7e0ad2207db1bce`.
- `sha256sum -c --ignore-missing SHA256SUMS.txt`: OK.
- `gh release verify` and `gh release verify-asset`: the archive matches GitHub's signed attestation
  for this immutable release.
- `gh attestation verify`: HTTP 404. The project publishes no build provenance, so nothing proves
  which source the archive was built from.
- Unpacked to `~/.local/opt/blood-0.0.28`, no sudo. `blood --version` prints
  `blood 0.0.28 (#cfa97bf2, store vintage #b6a0044a)`.
- Blood's `docs/targets.md` lists linux-arm64 as cross-built and smoke-tested under QEMU. Its full
  test suite does not run on ARM64 Linux upstream.

### 21:10 What counts as "its own tests"

Decided before running them: the four groups in Blood's nightly `full-tests` job (`std/`,
`compiler/`, `pkg/`, `apps/`), from the source at the release's commit, with that job's command
(`blood test --all-reaching`) and settings (`BLOOD_STD_STORE=0`, `BLOOD_TEST_TIMEOUT_MS=120000`).
Its native packages for `pkg/` (blst, ngtcp2, secp256k1, OpenBLAS) are not installed here, because
that needs root.

### 21:11 Scope change

Sam asked at 21:11 for the goal on `feat/blood` to become a full rewrite of the daemon in Blood, as a
series of stacked pull requests. The plan's slices 1 and 2 become the first of them. The start gate
stays first, and the time box does not change.

### 21:10 `std/`: 5642 passed, 2 failed, 10 skipped (239 s)

Both failures are in `std.perf`, which reads CPU performance counters:

1. `perf_sampler_exit_ok reads raw wait status words and sample_exec follows it`
   (`std/perf_tests.blood:971`) fails every time, also in a clean systemd service. **The test is
   wrong, not the code it tests.** It means to run `kill -TERM $$`, but `$$` in a Blood string is one
   `$`, so the shell runs `kill -TERM $` and never signals itself. Here bash as `/bin/sh` prints an
   error and still exits 0, so the assertion cannot hold. With the `$$` written correctly in a small
   program, the function returned the right answer.
2. `HwCounters reads real user-space counters when host PMU is available`
   (`std/perf_tests.blood:222`) depends on the core. Pinned to the performance cores it passed 3 of 3
   runs, pinned to the efficiency cores it failed 3 of 3 with a count of 0.

A guess that the shell's ignored signals caused the first failure was wrong.

### 21:14 to 21:32 Failed attempt: ran the machine out of memory

Two `compiler/` shards ran side by side, each limited to 5 GB. That limit did not cover swap. They
filled memory and swap, and at 21:32:21 the kernel killed one of them (the only process it killed).
The other was stopped by hand. Neither shard gave a result. From here each folder runs on its own,
with limits on both memory and swap, on the performance cores.

### 21:33 to 21:36 Second mistake: two folders at once again

Two lanes ran side by side, each limited to 1.9 GB. Load reached about 96 and Sam's laptop became
unusable. At 21:35:48 the limit killed `compiler/runner/`. Both lanes were stopped at 21:36.

**Rule from Sam since then:** one Blood process at a time, inside
`systemd-run --user --scope -p MemoryMax=3G -p MemorySwapMax=1G -p CPUQuota=400% nice -n 19 ionice -c3`,
with at most 4 jobs. A test group that cannot finish within that is a finding, not a reason to raise
the limits. `pkg/` is skipped, because its native packages need root. A lock file enforces the
"one at a time" part.
