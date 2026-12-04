# macOS checklist

Issue [#44](https://github.com/agent-workflow-kit/review-run/issues/44). It lists everything that
differs on macOS, how each item is checked, and what only a person at a Mac can check. The platform
rules are in [interface.md](interface.md#platform-notes): on macOS everything works except the code
run, which is `skipped(sandbox_unsupported)` unless `sandbox` is `preferred` or `off`.

## Status at a glance

| Part | State |
| --- | --- |
| Model-free checks on a GitHub-hosted macOS runner | Workflow written (`macos-checklist.yml`, manual only); **not yet run** (see [Results](#results)) |
| Process identity (lease holder death) without `/proc` | Implemented through `ps` and `sysctl` ([procid.py](../src/review_run/procid.py)); fake-tested on Linux; real-OS test runs on macOS only |
| Everything that needs a person at a Mac | Not run; commands below |
| Code run on macOS | Blocked: no sandbox until [#48](https://github.com/agent-workflow-kit/review-run/issues/48) |
| Import bug [#152](https://github.com/agent-workflow-kit/review-run/issues/152) | Fixed in main: the CLI no longer reads `os.O_PATH` at import, and `prune` has a macOS chmod path (`O_EVTONLY` open plus `fchmod`). Verified only under simulated non-Linux platforms on Linux; **not verified on a real Mac**, so the CLI items below may still fail there for other reasons |

Legend for the **How** column: `runner` = automated on the hosted runner, model-free, started by
hand (Actions, `macos-checklist`, Run workflow); `human` = needs a person at a Mac; `blocked` =
cannot be done yet.

## Automated on the hosted runner (`runner`)

The workflow [`macos-checklist.yml`](../.github/workflows/macos-checklist.yml) runs on
`workflow_dispatch` only (never on push or pull request), with `contents: read`, no secrets and no
model call. It needs Python 3.13 and `uv` only. It prints a results table in the job summary.
The subset and full-suite steps run even when the CLI smoke step fails (`if: ${{ !cancelled() }}`),
so one run gives all the evidence; the job stays red through the smoke step's exit code.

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
| R9 | `skipped(sandbox_unsupported)` on `darwin` (required) and the lowered run under `preferred` | runner (fakes), informational | `tests/test_sandbox.py` (platform parametrization), `tests/test_coderun.py`, `tests/test_dryrun.py` (those fake the platform on every OS); these files are in the full suite only, not in the gating subset, so a failure there is a finding, not a gate failure |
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
| H14 | Unsandboxed code run limits | human | Only with a throwaway repository: under `preferred`, a command that calls `setsid` can outlive the run (no subreaper on macOS): confirm the documented behavior and record it. Do not run this against a repository you do not control. |
| H15 | `prune` of a mode-000 run directory | human | Only with a scratch state directory: `export HOME=$(mktemp -d) XDG_CONFIG_HOME=$HOME/.config XDG_STATE_HOME=$HOME/.local/state`, then H5 in that shell to get a finished run (or any `done`/`failed` run in that scratch store). `chmod 000 "$XDG_STATE_HOME/review-run/runs/<run id>"`, then `review-run prune --older-than 0 --dry-run` and `review-run prune --older-than 0 --json`. Record the result for that run and whether the directory is gone (`ls "$XDG_STATE_HOME/review-run/runs"`). Unverified expectation: `prune` gives the directory mode 0700 first and deletes it (`deleted`); the macOS branch of `prune.py` (opens the directory with `O_EVTONLY`, then `fchmod`; implemented after [#152](https://github.com/agent-workflow-kit/review-run/issues/152), tested only with a simulated platform) is what this item checks, and the failure mode to look for is `failed` with reason `delete_failed` or `unsafe_path`. Never run it against your real state directory. |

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

## Results

Nothing has been executed on macOS yet. Record results here (date, macOS version, architecture,
tool versions, the runner label or the Mac, pass or fail with the output for each failure).

| Date | Where | Items | Result |
| --- | --- | --- | --- |
| (none) | hosted runner | R1 to R10 | not run: the workflow can be started only after it is on the default branch |
| (none) | person at a Mac | H1 to H15 | not run |

Acceptance criteria of #44: the checklist executed on macOS and recorded (open: this file holds
the checklist; the run is the human part); the code run records
`skipped(sandbox_unsupported)` unless `sandbox` is `preferred` or `off` (R9 covers the logic with
fakes; H13 the real run); each failure gets its own issue (so far #152, fixed in main and not yet verified on a real Mac).
