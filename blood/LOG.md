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
with limits on both memory and swap.

### 21:33 to 21:36 Second mistake: two folders at once again

Two lanes ran side by side, each limited to 1.9 GB. Load reached about 96 and Sam's laptop became
unusable. At 21:35:48 the limit killed `compiler/runner/`. Both lanes were stopped at 21:36.

**Rule from Sam since then:** one Blood process at a time, inside
`systemd-run --user --scope -p MemoryMax=3G -p MemorySwapMax=1G -p CPUQuota=400% nice -n 19 ionice -c3`,
with at most 4 jobs. A test group that cannot finish within that is a finding, not a reason to raise
the limits. `pkg/` is skipped, because its native packages need root. A lock file enforces the
"one at a time" part.

### 21:36 to 21:53 `compiler/` and `apps/`, one folder at a time under the limits

| Group | Passed | Failed | Refused | Skipped | Folders that finished |
|---|---|---|---|---|---|
| `std/` | 5642 | 2 | 0 | 10 | 1 of 1 |
| `compiler/` | 5719 | 0 | 0 | 0 | 24 of 35 |
| `apps/` | 3251 | 3 | 5 | 0 | 24 of 24 |
| `pkg/` | not run | | | | 0 of 92 |

The counts are as Blood prints them, one row per folder, summed. A few folders finished earlier in the
evening, under the limits in use then.

**Eleven `compiler/` folders did not finish.** Each reached 3 GB of memory and 1 GB of swap and was
killed after 7 to 50 seconds, without printing a result: `check`, `diag`, `drive`, `drive_core`, `emit`,
`eval`, `lint`, `llvm`, `own`, `query` and `runner`. They hold the type checker, the ownership checker
and the code generator. Running them file by file was not tried.

**`apps/` failures**, each repeated once with the same result:

- `bdu`: five tests were refused by Blood itself. `bdu.run_tui_with` does not compile:
  `BIR ownership rule BorrowedDef: borrowed register defined by a non-borrowing op`
  (`apps/bdu/tui.blood:627`). So the release cannot build part of its own source here. Blood has
  several open issues with this error, such as
  [#1342](https://github.com/anomalyco/blood/issues/1342) and
  [#11555](https://github.com/anomalyco/blood/issues/11555), where `blood check` accepts the code and
  `blood build` refuses it.
- `bdu`: `-L descends inner symlinked dirs once, skips cycles, and honors -l` compares disk usage.
  Cause not looked into. The disk is btrfs. In the repeat, a second `bdu` test also failed; its name
  was not kept.
- `bwc`: `a size with no block behind it is read, not trusted` expects `/sys/kernel/fscaps` to report
  4096 bytes. Cause not looked into.
- `bdev`: `gen-errors: live output matches skills/blood/references/errors.md byte-for-byte`. The
  release's generated page differs from the one in its source. Cause not looked into.

## Start gate, first decision: failed

Replaced by the [final decision](#start-gate-final-decision-failed) below, after the unfinished folders ran again.

2026-12-31, Blood 0.0.28. The rule is "Blood installs from a verified archive and its own tests pass
on the ARM64 test machine within one day."

- Installs from a verified archive: **yes**.
- Its own tests pass: **no**. 5 failed, 5 were refused, 11 `compiler/` folders could not finish within
  the memory this machine can spare, and `pkg/` was not run.

Slice 1 was not started, and the thresholds are unchanged. Some of these failures say little about
code stintd would use, but leaving them out after seeing them would be a change to the rule. That is
Sam's decision, and the plan must then say why.

## 2027-01-01: the eleven unfinished folders again, with more memory

The 3 GB + 1 GB limit was not part of the plan. Sam's coordinating session set it to keep the laptop
usable. At 04:30 Sam chose to run the eleven folders again with 10 GB of memory and 2 GB of swap,
strictly one after another, and then to decide the gate.

The command and settings were the same (`blood test --all-reaching`, `BLOOD_STD_STORE=0`,
`BLOOD_TEST_TIMEOUT_MS=120000`, 4 jobs), with a new test store, `CPUQuota=600%`, `nice -n 19`,
`ionice -c3`, and the performance cores. Memory is systemd's peak for the scope.

| Folder | Passed | Failed | Refused | Skipped | Time | Peak memory | Peak swap |
|---|---|---|---|---|---|---|---|
| `runner` | 165 | 0 | 0 | 0 | 148 s | 8.3 GB | 2.0 GB |
| `diag` | 204 | 0 | 0 | 0 | 61 s | 6.3 GB | 0.6 GB |
| `lint` | 509 | 0 | 0 | 0 | 55 s | 6.0 GB | 0.04 GB |
| `drive_core` | 1061 | 1 | 0 | 6 | 66 s | 6.1 GB | 0.4 GB |
| `eval` | 1503 | 0 | 0 | 0 | 199 s | 6.1 GB | 0.5 GB |
| `emit` | 1184 | 35 | 0 | 0 | 152 s | 6.4 GB | 0.9 GB |
| `own` | 1432 | 0 | 0 | 0 | 123 s | 5.8 GB | 0.4 GB |
| `query` | 1140 | 0 | 0 | 0 | 151 s | 6.9 GB | 1.6 GB |
| `llvm` | 1860 | 15 | 0 | 1 | 106 s | 6.1 GB | none |
| `check` | 2537 | 0 | 0 | 0 | 142 s | 6.1 GB | 0.6 GB |
| `drive` | no result | | | | killed at 536 s | 8.5 GB | 2.0 GB |

- **`drive` did not finish.** It had used all its swap and 8.5 GB of memory when `systemd-oomd`, the
  laptop's own guard, killed it at 05:00:35 because programs were waiting on memory more than 60% of
  the time. It was not run again, and the guard was left on. Around the same time the laptop's speaker
  protection service failed and restarted twice.
- **`emit`, 35 failures:** all are tests of LLVM loaded inside the compiler, and Blood loaded none
  here. LLVM 23.1 is installed as `/usr/lib/libLLVM.so.23.1`. The paths Blood lists are Debian and
  Ubuntu ones, so this is probably why. Setting `BLOOD_LIBLLVM` was not tried. Without it Blood
  compiles with clang instead.
- **`llvm`, 15 failures:** 8 pass an x86-64 `-march` to clang, which refuses it because it is building
  for ARM. Of the other 7, at least one looks for an x86-64 register in ARM output. The rest were not
  looked into.
- **`drive_core`, 1 failure:** a test of how Blood finds `llvm-profdata`
  (`compiler/drive_core/toolchain/host_tool_tests.blood:197`). Cause not looked into.

These failures were not repeated.

### All results

| Group | Passed | Failed | Refused | Skipped | Folders that finished |
|---|---|---|---|---|---|
| `std/` | 5642 | 2 | 0 | 10 | 1 of 1 |
| `compiler/` | 17314 | 51 | 0 | 7 | 34 of 35 |
| `apps/` | 3251 | 3 | 5 | 0 | 24 of 24 |
| `pkg/` | not run | | | | 0 of 92 |

## Start gate, final decision: failed

The plan says "its own tests pass". It makes no exception for wrong tests, for tests of features
stintd would not use, or for tests that assume another kind of computer. So everything counts:

- **The `std` test with the `$$` mistake counts.** It fails every time, although the code it tests is
  right. Without it the gate still fails.
- **The `HwCounters` failure counts.** The test machine has efficiency cores, and the test fails on them.
- **The 3 `apps/` failures count.** Two were repeated and failed again in full runs, one on its own.
- **The 5 `BorrowedDef` refusals count, and matter most.** They are not wrong tests. Blood's compiler
  refuses code in its own release, and the port would depend on that compiler.
- **The 51 `compiler/` failures count.** Many come from tests that assume x86-64 or Debian's folders.
  That is also the finding: upstream does not run this suite on ARM64 Linux.
- **`drive` counts as not passed,** because it gave no result. So does `pkg/`, which was not run.

The larger limit did remove one doubt: the type checker (`check`) and the ownership checker (`own`)
pass all their tests here.

The thresholds are unchanged and nothing has been ported. Going on would need a changed rule, with the
reason in the plan, and that is Sam's decision.

## To resume

- Blood is in `~/.local/opt/blood-0.0.28`. Its source and the test logs are in
  `~/.cache/stintd-blood-gate`; `res/SUMMARY` has one line per folder. The test stores were deleted
  to free disk space, and Blood rebuilds them. `res2/SUMMARY` has the 2027-01-01 rerun.
- `tools/bl` there runs one command under the limits and holds the lock.
- Open question for Sam: does the gate rule change? Nothing is ported until Sam says so.
- If the port goes ahead, the next step is `blood/PLAN.md`, then slice 1. Build every example, not
  only `blood check` it, because of the `BorrowedDef` issues.
