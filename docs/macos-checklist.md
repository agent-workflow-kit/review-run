# macOS checklist

Issue [#44](https://github.com/agent-workflow-kit/review-run/issues/44). It lists everything that
differs on macOS, how each item is checked, and what only a person at a Mac can check. The platform
rules are in [interface.md](interface.md#platform-notes): on macOS everything works except the code
run, which is `skipped(sandbox_unsupported)` unless `sandbox` is `preferred` or `off`.

## Status at a glance

| Part | State |
| --- | --- |
| Model-free checks on a GitHub-hosted macOS runner | Run on `macos-latest` (macOS 26, arm64, Python 3.13): green after the fixes below (CLI smoke 4 of 4, gating subset 668 passed, full suite 0 failed, 99 skipped, latest run 47290304925); the first run failed. See [Results](#results) and [First hosted run](#first-hosted-run-what-failed-and-why). A hosted runner is model-free and is not a real-Mac interactive check |
| Process identity (lease holder death) without `/proc` | Implemented through `ps` and `sysctl` ([procid.py](../src/review_run/procid.py)); fake-tested on Linux; real-OS test runs on macOS only |
| Everything that needs a person at a Mac | Not run; commands below |
| Code run on macOS | Blocked: no sandbox until [#48](https://github.com/agent-workflow-kit/review-run/issues/48). The unsandboxed command supervisor (`sandbox: off`, lowered `preferred`) does not end or report a command's leftover descendants on macOS: [#156](https://github.com/agent-workflow-kit/review-run/issues/156) |
| Import bug [#152](https://github.com/agent-workflow-kit/review-run/issues/152) | Fixed in main: the CLI no longer reads `os.O_PATH` at import. Verified on a hosted macOS runner (`--version`, `list --json`, `validate` and the whole unit suite import and run); the `prune` macOS chmod path of #152 was wrong and is replaced (see the findings below); **not verified on a person's Mac** |

Legend for the **How** column: `runner` = automated on the hosted runner, model-free, started by
hand (Actions, `macos-checklist`, Run workflow); `human` = needs a person at a Mac; `blocked` =
cannot be done yet.

## Automated on the hosted runner (`runner`)

The workflow [`macos-checklist.yml`](../.github/workflows/macos-checklist.yml) runs on
`workflow_dispatch` only (never on push or pull request), with `contents: read`, no secrets and no
model call. It needs Python 3.13 and `uv` only. It prints a results table in the job summary.
The subset and full-suite steps run even when the CLI smoke step fails (`if: ${{ !cancelled() }}`),
so one run gives all the evidence; the job stays red through the smoke step's exit code. The runner's shell is `bash -e`, so the smoke step switches `-e` off (`set +e`): the commands that are expected to exit 12 and 2 must not end the step before their rows are written. The full suite step is `continue-on-error`, so its step shows green even with failures: read its `passed/failed` line and the Test results table of the job summary (`-rs` lists every skip with its reason in the log).

| # | Item | How | What proves it |
| --- | --- | --- | --- |
| R1 | `review-run --version` works | runner | CLI smoke row, exit 0 |
| R2 | `list --json` on an empty store exits 0 | runner | CLI smoke row, exit 0 |
| R3 | `validate` with a good config reaches the tool check (exit 12, siblings not installed) and with a bad config stops at the config (exit 2) | runner | CLI smoke rows |
| R4 | Process identity: `ps`/`sysctl` source builds `<pid>:<boot session>:<start epoch>`, a live process matches, a killed one does not, a changed start time does not | runner | `tests/test_procid_macos.py::test_real_macos_identity_roundtrip` (macOS only) and the fake-gateway tests |
| R5 | State file modes: state root 0700, `state.db` and its `-wal`/`-shm` 0600, audit and log files 0600 | runner | `tests/test_store.py`, `tests/test_fsmodes.py` in the subset |
| R6 | Path handling: `/private/var` realpath of temp directories, `O_NOFOLLOW` opens, symlink refusals | runner | `tests/test_path_hardening.py`, `tests/test_fsmodes.py` |
| R7 | Case-insensitive default file system does not break path handling | runner | environment probe row (`case-insensitive`) plus the R6 tests |
| R8 | BSD tool differences in the fake-tool tests (`cron`, gateway) | runner | `tests/test_cron.py`, `tests/test_gateway.py` |
| R9 | `skipped(sandbox_unsupported)` on `darwin` (required) and the lowered run under `preferred` | runner (fakes), informational | `tests/test_coderun.py`, `tests/test_dryrun.py`, `tests/test_non_linux_import.py` (those fake the platform on every OS); in the full suite only, not in the gating subset, so a failure there is a finding, not a gate failure. The tests that need a working bwrap or `O_PATH`/`/proc/self/fd` are skipped off Linux with a stated reason (`tests/linux_only.py`) |
| R10 | The rest of the unit suite on macOS, for information (includes R9) | runner, informational | "full" row of the job summary; failures there that are not in the subset are findings, not gate failures |

Rows R1 to R8 gate the job (CLI smoke and the model-free subset); R9 and R10 are informational.

What the runner does not prove: anything with a real terminal, `tmux`, `iTerm`, the Keychain, a
logged-in Claude Code, a real `crontab` or a TCC prompt. A hosted runner is also not a person's
Mac: it answers "does the model-free code run on macOS", not the human items below.

## Needs a person at a Mac (`human`)

Run these on a Mac you own, with a throwaway state directory where noted. Paste the output into the
issue or into [Results](#results). Replace `<pr>` with a pull request of a throwaway repository you
can read; nothing in the checks below posts to it.

Install the prerequisites once:

```bash
brew install tmux uv
uv tool install git+https://github.com/agent-workflow-kit/review-run
uv tool install git+https://github.com/agent-workflow-kit/forgectl
uv tool install git+https://github.com/agent-workflow-kit/pr-comment
uv tool install git+https://github.com/agent-workflow-kit/agent-spawn
uv tool install git+https://github.com/agent-workflow-kit/claude-session
sw_vers; uname -m; python3 --version; review-run --version
```

| # | Item | How | Commands and expected result |
| --- | --- | --- | --- |
| H1 | Install | human | The commands above finish. `review-run --version` prints `review-run <version>` (the import bug [#152](https://github.com/agent-workflow-kit/review-run/issues/152) is fixed in main; this is the first real-Mac check of it). |
| H2 | Config | human | `review-run validate` exits 0 when the config and the sibling tools are fine; otherwise it names what is missing (exit 2 or 12). Paste the output. |
| H3 | State directory | human | `ls -ld ~/.local/state/review-run` shows `drwx------`; `ls -l ~/.local/state/review-run` shows `state.db` (and `state.db-wal`, `state.db-shm` after a run) as `-rw-------`. |
| H4 | Lease holder death (needs the ps source) | human | Use the tool's own interpreter, because plain `python3` cannot import `review_run`: `"$(uv tool dir)/review-run/bin/python"` (the tool environment is expected at `<uv tool dir>/<tool name>`; if that path does not exist, list `$(uv tool dir)` and use the matching directory). Start `sleep 300 &` and note its PID, then run `"$(uv tool dir)/review-run/bin/python" -c "from review_run import procid; i = procid.identity_of(PID); print(i.text(), procid.check(i))"` with the real PID. Unverified expectation: it prints the identity text `<pid>:<uuid>:<epoch>` followed by `True`. Keep the identity text (the first word, without `True`), then `kill PID` (that exact PID). With the process gone `identity_of` returns `None`, so check the kept identity instead: `... -c "from review_run import procid; i = procid.ProcIdentity.parse('<kept text>'); print(procid.check(i))"`, expected `False` (unverified expectation). |
| H5 | `run` headless | human | `review-run run <pr>` ends `done` (exit 0) and `review-run show <run>` prints the draft. Needs a logged-in Claude Code. Add `--pr-comments off` (the default, so this only makes it explicit): nothing is posted to the pull request either way, the draft is only stored. Cost: an estimate of a few cents on a small pull request, not measured. |
| H6 | `resume` | human | Make the skill ask for input (a `guidelines_file` that tells it to escalate), then `review-run resume <run> --prompt-file answer.txt` ends `done`. |
| H7 | `cancel` | human | `review-run run <pr> --no-wait`, then `review-run cancel <run>`; `review-run show <run>` is `cancelled` and no agent is left (`agent-spawn list`). |
| H8 | `reconcile` | human | `review-run run <pr> --no-wait`, find the runner process with `ps -ax -o pid,ppid,lstart,command` and look for the `review-run run` line (the `review-run run` process started by this command; the runner PID is not part of the public interface), check the command column, then `kill <pid>` for that exact PID only. Wait for the lease window or run `review-run reconcile`. Unverified expectation: the run reaches a terminal state and `reconcile` reports it. On macOS the dead holder must be seen as dead by H4 (otherwise it falls back to expiry, 5 minutes). |
| H9 | `cron` | human | `review-run cron install --dry-run` prints the five-line block. Before the real install, back up the crontab with `crontab -l > ~/crontab.backup` (an empty crontab makes `crontab -l` fail: then the backup is empty) and review the managed block the dry run printed: `review-run cron install` writes your real crontab. Then `review-run cron install`, `crontab -l` shows the block, `review-run cron uninstall` removes it; to restore the original afterwards run `crontab ~/crontab.backup` (or `crontab -r` if it was empty). On a Mac where `crontab` is protected, macOS may ask for Full Disk Access for the terminal app (System Settings, Privacy & Security, Full Disk Access): record the prompt and the exit code of `review-run cron install` before and after granting it. Unverified expectations: the prompt appears, and without the grant the exit is 12 with `failed`/`lower_failed`, never a partial write. |
| H10 | Session sandbox (Claude Code's own `sandbox-exec`) | human | After H5, `review-run show <run> --json` and the run's warnings: a lowered or missing session sandbox is a loud warning, never silent. Record what `show` prints about the sandbox and what `claude-session status <session> --json` reports. |
| H11 | Interactive mode | human | `tmux new -s rr`; in it `review-run run <pr> --mode interactive`. A window opens, the review finishes, the run is `done` with `skill_checked: false` and the warning `skill_unchecked`. Record the terminal (Terminal.app or iTerm2 version). |
| H12 | `tui` | human | `review-run tui` in `tmux` and in a plain terminal: the table draws, `q` quits, the terminal is restored (`stty -a` equals the value before). |
| H13 | `skipped(sandbox_unsupported)` | human | With `sandbox: required` and `run_pr_code` set for a repository, `review-run run <pr>` ends `done` and `show` prints the code run as `skipped(sandbox_unsupported)`. With `sandbox: preferred` the command runs unsandboxed with the warning `sandbox_lowered` (see H14). |
| H14 | Unsandboxed code run limits | human | Only with a throwaway repository: under `preferred`, a command that calls `setsid` can outlive the run and a command left running is neither ended nor reported (no `/proc`, no pidfd and no parent-death signal on macOS; known, [#156](https://github.com/agent-workflow-kit/review-run/issues/156)): confirm and record it. Do not run this against a repository you do not control. |
| H15 | `prune` of a mode-000 run directory | human | Only with a scratch state directory: `export HOME=$(mktemp -d) XDG_CONFIG_HOME=$HOME/.config XDG_STATE_HOME=$HOME/.local/state`, then H5 in that shell to get a finished run (or any `done`/`failed` run in that scratch store). `chmod 000 "$XDG_STATE_HOME/review-run/runs/<run id>"`, then `review-run prune --older-than 0 --dry-run` and `review-run prune --older-than 0 --json`. Record the result for that run and whether the directory is gone (`ls "$XDG_STATE_HOME/review-run/runs"`). Expectation: `prune` gives the directory mode 0700 first and deletes it (`deleted`). The hosted macOS runner already ran the real call (`tests/test_non_linux_import.py::test_prune_removes_a_mode_000_run_dir_on_a_real_mac`, `tests/test_prune.py`): the macOS branch of `prune.py` compares the entry with the one it saw, then `chmod`s it by name below the parent descriptor without following a link (`O_EVTONLY` is refused with EACCES on a mode-000 directory, so the first design could not work). This item is the check on a person's Mac with the real CLI; the failure mode to look for is `failed` with reason `delete_failed` or `unsafe_path`. Never run it against your real state directory. |

## Blocked (`blocked`)

| # | Item | Why |
| --- | --- | --- |
| B1 | Sandboxed code run on macOS | No Seatbelt profile yet: [#48](https://github.com/agent-workflow-kit/review-run/issues/48). Until then the code run is skipped on macOS and runs unsandboxed only with the user's own `preferred` or `off`. |

## Process identity on macOS

Linux builds `<pid>:<boot id>:<start ticks>` from `/proc`. On macOS
[procid.py](../src/review_run/procid.py) builds the same text through the gateway (no new
dependency):

- boot part: `/usr/sbin/sysctl -n kern.bootsessionuuid` (a UUID that changes at every boot);
- start part: `/bin/ps -o lstart= -p <pid>` run with `TZ=UTC`, `LC_ALL=C` and a fixed `PATH`,
  parsed with fixed English weekday and month tables (not `strptime`, which follows the process `LC_TIME`) and stored as UTC epoch seconds. Each of the two calls has a 2 second timeout, so the worst case stays under the store's 5 second busy timeout (`check` can run inside a store write transaction).

Semantics are those of Linux: a different boot or start time means a different process (PID reuse
protection); no process means dead (`check` is `False`). The differences: the start time has a
resolution of one second (a PID reused inside the same second of the same boot is not told apart;
macOS assigns PIDs sequentially, so this is not a practical case), and `check` is `None`
(inconclusive, callers fall back to expiry times as before) for a stored placeholder identity (`unknown:0`, built when no source worked) and when `sysctl` or `ps` cannot be
started, time out, fail with a message, or print something unparseable. Only `ps` exiting 1 with
no output counts as "no such process". The stored text has the same shape as on Linux
(`<pid>:<boot>:<digits>`), so the store format and lease rules are unchanged. A store moved between
Linux and macOS never matches (different boot part), as between two Linux boots.

Choice of source: `ps` was chosen over `sysctl kern.proc.pid` and `libproc` through `ctypes`
because those need struct layouts that differ between macOS versions and architectures, and
because `ps` is the one source that goes through the gateway fakes.

## First hosted run: what failed and why

Run [47258438991](https://github.com/agent-workflow-kit/review-run/actions/runs/47258438991)
(`macos-latest`, first dispatch of the workflow) failed: exit code 12 in the CLI smoke step, 121
failures and 2 errors in the gating subset, 1501 failures and 54 errors in the full suite (6380
passed). Almost all of it was one cause. Every failure was classified; none is hidden by a skip
without a reason.

| Failure | Class | Cause and fix |
| --- | --- | --- |
| CLI smoke ended at the first `validate` (exit 12 is the expected answer) | test environment | The runner's shell is `bash -e`; the step now runs with `set +e` so the rows for exit 12 and 2 are written |
| About 1100 tests died in `tests.proc_guard.RealProgramRefused: '/usr/sbin/sysctl'`, 26 more with `unscripted gateway call` | test environment | On macOS every runner identity goes through `ps` and `sysctl`; the test process guard refuses real programs and the fake gateway has no script for them. An autouse fixture (`macos_process_identity` in `tests/conftest.py`) gives every test except `test_procid_macos.py` the real read-only tools outside the gateway; the real-OS identity test is marked `real_process_table` and the guard allows exactly `/bin/ps` and `/usr/sbin/sysctl` for it |
| `PermissionError: Operation not permitted` in `os.killpg` (over 100 tests: every unsandboxed code run, `gateway` hooks) | **product** | macOS answers EPERM, not ESRCH, for a process group whose only member is the unreaped zombie leader. `gateway._kill_group` treats EPERM as "nothing left to kill" on `darwin` only; Linux still raises. Tests: `tests/test_gateway.py::test_kill_group_*` |
| `FileNotFoundError: audit.jsonl` from two threads delivering a hook at once | **product** | macOS can answer ENOENT to an `O_CREAT` open that races another creator of the same name in an existing directory. `audit._open_safe` retries an `O_CREAT` open a bounded number of times (5); an open without `O_CREAT` is never retried. Tests: `tests/test_audit_open_retry.py` |
| `prune` of a mode-000 run directory ended `delete_failed` (4 tests) | **product** | The macOS branch added for [#152](https://github.com/agent-workflow-kit/review-run/issues/152) opened the directory with `O_EVTONLY` to pin it; macOS refuses that open with EACCES like any other. It now compares the entry with the one `lstat`-ed, `chmod`s it by name below the parent descriptor without following a link (`fchmodat` with `AT_SYMLINK_NOFOLLOW`) and compares again. The residual is a same-user swap between the comparison and the `chmod` (the state root is private, and that user can chmod the target directly). The Linux path (`O_PATH` and `/proc/self/fd`) is unchanged. Tests: simulated in `tests/test_non_linux_import.py`, real in `test_prune_removes_a_mode_000_run_dir_on_a_real_mac` |
| Unsandboxed code run: a `setsid` grandchild is not ended or reported, a timeout ends as `SIGKILL` with `timed_out: false`, the command outlives a killed supervisor or runner | **product, larger** | The supervisor needs `/proc`, a pidfd and `PR_SET_PDEATHSIG`, none of which macOS has. Design work: [#156](https://github.com/agent-workflow-kit/review-run/issues/156). The five tests are skipped on macOS in `tests/linux_only.py` with that issue |
| Tests with a fake `bwrap` or `open_ro_binds` (`test_sandbox.py`, 31 sandboxed code-run tests, 43 cases, in `test_codeexec.py`, `test_coderun.py`, `test_dryrun.py`, `test_crash_run.py`) | Linux-only feature | `sandbox.probe()` is `unsupported` off Linux by design and `open_ro_binds` needs `O_PATH` and `/proc/self/fd`. These tests are skipped off Linux with a reason each in `tests/linux_only.py`; a Linux test checks that every listed name still exists. Tests that only need the Linux verdict of the probe use the `linux_probe` fixture and run on macOS. Current table: 47 tests (78 cases): 31 sandboxed code-run tests (43 cases), 11 that need `O_PATH` and `/proc/self/fd` (30 cases) and the 5 of #156 |
| `/proc`-based helpers in tests (`alive`, process-group scan of the guard, `/proc/<pid>/cwd`) | test environment | `process_state()` in `tests/proc_guard.py` reads `/proc` or the real `ps`; the guard's group scan uses the signal-0 probe where there is no `/proc`. Two hook and signal tests had passed vacuously on macOS and now check |
| `test_config.py` and `test_config_hardening.py`: a group-writable config in the user's own group was refused | test environment, and a macOS fact | On macOS every account's primary group is the shared `staff`, which also lists `root`, so group write is never private there; a BSD directory also hands its own group to new files. The test expects the refusal where the group is shared, and the temporary root gets the user's group. For a user: `chmod 600 config.yaml` (or 644) |
| Paths too long: the fix command for a group-writable bundled plugin dropped the path, `AF_UNIX path too long` | test environment | macOS's per-user temp directory resolves to `/private/var/folders/xx/.../T`, 100+ characters. Tests on macOS use `/tmp/rrt-<uid>` (a short root, with the user's group) as the pytest temp root |
| `test_plugin_hash.py` (two tests) | test environment | APFS refuses file names that are not valid UTF-8 (EILSEQ); skipped on darwin |
| `test_label_recovery.py`, `test_reconcile.py` (simulate "no boot id") | test environment | They patched only the `/proc` source; they now patch the macOS source too |
| `test_prune.py::test_without_proc_the_chmod_is_a_closed_failure_with_no_fallback` | Linux-only feature | It tests the `/proc/self/fd` chmod; skipped off Linux. The macOS equivalent (a failed chmod is a closed failure) is `test_prune_on_macos_a_failed_chmod_is_a_closed_failure` |

Not a failure, but worth knowing: the full suite takes about 16 minutes on the hosted runner (7800
tests, about 0.12 s each; no single slow test), against a few minutes on Linux, so the job timeout
is 35 minutes.

## Results

Hosted runner results are model-free and are not a real-Mac interactive check. The runs below are
all on `macos-latest`: macOS 26.7.2, arm64, Python 3.13.17 (from the `uv` managed interpreter),
`/bin/ps`, a case-insensitive temp file system, `TMPDIR` under `/private/var/folders/...`. The
branch of runs 2 to 7 is `fix/macos-run1` (the fixes of this section); run 1 is `main` as of the
first dispatch. Date of all runs: 2026-12-04.

| Run | Commit | CLI smoke | Gating subset | Full suite (informational) | Duration (full) |
| --- | --- | --- | --- | --- | --- |
| [47258438991](https://github.com/agent-workflow-kit/review-run/actions/runs/47258438991) | `main` | ended at the first `validate` (shell `-e`) | 121 failed, 2 errors, 542 passed, 2 skipped | 1501 failed, 54 errors, 6380 passed, 17 skipped | 6 min 12 s |
| [47270538459](https://github.com/agent-workflow-kit/review-run/actions/runs/47270538459) | round 1 | 4 of 4 pass | 1 failed, 665 passed, 2 skipped | 102 failed, 7833 passed, 18 skipped | 17 min 56 s |
| [47273684535](https://github.com/agent-workflow-kit/review-run/actions/runs/47273684535) | round 2 | 4 of 4 pass | 666 passed, 2 skipped | 12 failed, 7839 passed, 108 skipped | 16 min 19 s |
| [47276110610](https://github.com/agent-workflow-kit/review-run/actions/runs/47276110610) | round 3 | 4 of 4 pass | 666 passed, 2 skipped | 1 failed, 7847 passed, 110 skipped | 15 min 59 s |
| [47278395984](https://github.com/agent-workflow-kit/review-run/actions/runs/47278395984) | round 4 | 4 of 4 pass | 666 passed, 2 skipped | 0 failed, 7848 passed, 111 skipped | 16 min 29 s |
| [47280827250](https://github.com/agent-workflow-kit/review-run/actions/runs/47280827250) | fix branch before review | 4 of 4 pass | 666 passed, 2 skipped | 0 failed, 7848 passed, 111 skipped | 17 min 45 s |
| [47290304925](https://github.com/agent-workflow-kit/review-run/actions/runs/47290304925) | `1ad1fa3`, final tree after review | 4 of 4 pass | 668 passed, 2 skipped (24 s) | 0 failed, 7910 passed, 99 skipped, 169 deselected | 18 min 34 s (job total 19 min 36 s) |

What the last run shows, and what it does not:

- R1 to R8: pass (CLI smoke rows `--version` 0, `list --json` 0, `validate` good config 12,
  `validate` bad config 2; the gating subset; the real-OS identity round trip
  `test_real_macos_identity_roundtrip`; the real mode-000 `prune` test).
- R9, R10: the full suite of the latest run, 47290304925 (`1ad1fa3`, after the review fixes; 11
  tests that were skipped before now run on macOS), reports 0 failed, 7910 passed, 99 skipped and
  169 deselected. Its 99 skips are tallied from the `SKIPPED` lines of the log (`-rs`): 78 cases of
  the 47 tests named in `tests/linux_only.py` (43 cases of the 31 sandboxed code-run tests, which
  need a fake `bwrap` and the Linux sandbox or assert the Linux verdict of `sandbox.probe()`; 30
  cases that need `O_PATH` and `/proc/self/fd`; 5 for
  [#156](https://github.com/agent-workflow-kit/review-run/issues/156)), and 21 conditional skips in
  the tests themselves (13 in `test_config_semantic.py` for paths that do not exist on macOS or
  `/home`, 3 in `test_seccomp.py` for kernel headers, 2 in `test_plugin_hash.py` for file names that
  are not UTF-8, 2 in `test_procid_macos.py` that need `/proc`, 1 in `test_prune.py` for the
  `/proc/self/fd` chmod). 78 + 21 = 99. So R9 is covered only by the tests that fake the platform
  (`test_coderun.py`, `test_dryrun.py`, `test_non_linux_import.py`), not by a macOS sandbox.
  The earlier run 47280827250 predates the review fixes; its tally was 111 skips: 90 tests named
  in `tests/linux_only.py` (53 that need the bwrap sandbox, 32 that need `O_PATH` and
  `/proc/self/fd`, 5 for #156) and 21 conditional skips in the tests themselves.
- Limits of this evidence: a hosted runner, not a real Mac. The full-suite step is
  `continue-on-error`, so a green step proves nothing; the conclusion rests on its
  `passed/failed` line (0 failed) and on the log.
- Not covered: the `human` items H1 to H15 (a person at a Mac), the Seatbelt sandbox (#48),
  the unsandboxed code run's descendant handling (#156), the `macos-15-intel` image (not
  dispatched), and any Python other than 3.13.
- The full suite takes 16 to 19 minutes on the hosted runner (the first run was fast only because
  most tests failed at once).

| Date | Where | Items | Result |
| --- | --- | --- | --- |
| 2026-12-04 | hosted runner `macos-latest` (macOS 26.7.2, arm64, Python 3.13.17), latest run [47290304925](https://github.com/agent-workflow-kit/review-run/actions/runs/47290304925) on `1ad1fa3` of the fix branch (after the review fixes); the run before it, 47280827250, predates them | R1 to R10 | pass (see above); the first run, 47258438991, failed and is explained in [First hosted run](#first-hosted-run-what-failed-and-why) |
| (none) | person at a Mac | H1 to H15 | not run |

Acceptance criteria of #44: the checklist executed on macOS and recorded (open: the hosted runner
part is recorded; the human part is not run); the code run records
`skipped(sandbox_unsupported)` unless `sandbox` is `preferred` or `off` (R9 covers the logic with
fakes; H13 the real run); each failure gets its own issue (#152 fixed in main, its prune part
corrected here; [#156](https://github.com/agent-workflow-kit/review-run/issues/156) for the code
run supervisor; the other findings were fixed in this branch or are test-environment differences,
see the table above).
