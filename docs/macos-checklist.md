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
| Known product bug | [#152](https://github.com/agent-workflow-kit/review-run/issues/152): the CLI does not import on macOS (`os.O_PATH`); every item below that runs the CLI fails until it is fixed |

Legend for the **How** column: `runner` = automated on the hosted runner, model-free, started by
hand (Actions, `macos-checklist`, Run workflow); `human` = needs a person at a Mac; `blocked` =
cannot be done yet.

## Automated on the hosted runner (`runner`)

The workflow [`macos-checklist.yml`](../.github/workflows/macos-checklist.yml) runs on
`workflow_dispatch` only (never on push or pull request), with `contents: read`, no secrets and no
model call. It needs Python 3.13 and `uv` only. It prints a results table in the job summary.

| # | Item | How | What proves it |
| --- | --- | --- | --- |
| R1 | `review-run --version` works | runner | CLI smoke row, exit 0 |
| R2 | `list --json` on an empty store prints `"runs": []` | runner | CLI smoke row, exit 0 |
| R3 | `validate` with a good config reaches the tool check (exit 12, siblings not installed) and with a bad config stops at the config (exit 2) | runner | CLI smoke rows |
| R4 | Process identity: `ps`/`sysctl` source builds `<pid>:<boot session>:<start epoch>`, a live process matches, a killed one does not, a changed start time does not | runner | `tests/test_procid_macos.py::test_real_macos_identity_roundtrip` (macOS only) and the fake-gateway tests |
| R5 | State file modes: state root 0700, `state.db` and its `-wal`/`-shm` 0600, audit and log files 0600 | runner | `tests/test_store.py`, `tests/test_fsmodes.py` in the subset |
| R6 | Path handling: `/private/var` realpath of temp directories, `O_NOFOLLOW` opens, symlink refusals | runner | `tests/test_path_hardening.py`, `tests/test_fsmodes.py` |
| R7 | Case-insensitive default file system does not break path handling | runner | environment probe row (`case-insensitive`) plus the R6 tests |
| R8 | BSD tool differences in the fake-tool tests (`cron`, gateway) | runner | `tests/test_cron.py`, `tests/test_gateway.py` |
| R9 | `skipped(sandbox_unsupported)` on `darwin` (required) and the lowered run under `preferred` | runner (fakes) | `tests/test_sandbox.py` (platform parametrization), `tests/test_coderun.py`, `tests/test_dryrun.py` (those fake the platform on every OS) |
| R10 | The rest of the unit suite on macOS, for information | runner | "full" row of the job summary; failures there that are not in the subset are findings, not gate failures |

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
| H1 | Install | human | The commands above finish. `review-run --version` prints `review-run <version>` (blocked by [#152](https://github.com/agent-workflow-kit/review-run/issues/152) until fixed). |
| H2 | Config | human | `review-run validate` exits 0 when the config and the sibling tools are fine; otherwise it names what is missing (exit 2 or 12). Paste the output. |
| H3 | State directory | human | `ls -ld ~/.local/state/review-run` shows `drwx------`; `ls -l ~/.local/state/review-run` shows `state.db` (and `state.db-wal`, `state.db-shm` after a run) as `-rw-------`. |
| H4 | Lease holder death (needs the ps source) | human | `python3 -c "from review_run import procid; print(procid.current().text())"` prints `<pid>:<uuid>:<epoch>` (run it with the tool's Python: `uv tool run --from review-run python ...`). Start `sleep 300 &`, then in Python `procid.identity_of(<pid>)` is not `None` and `procid.check(...)` is `True`; after `kill <pid>` it is `False`. |
| H5 | `run` headless | human | `review-run run <pr>` ends `done` (exit 0) and `review-run show <run>` prints the draft. Needs a logged-in Claude Code. Cost: a few cents on a small pull request. |
| H6 | `resume` | human | Make the skill ask for input (a `guidelines_file` that tells it to escalate), then `review-run resume <run> --prompt-file answer.txt` ends `done`. |
| H7 | `cancel` | human | `review-run run <pr> --no-wait`, then `review-run cancel <run>`; `review-run show <run>` is `cancelled` and no agent is left (`agent-spawn list`). |
| H8 | `reconcile` | human | `review-run run <pr> --no-wait`, kill the runner by its exact PID (`ps -o pid,lstart,command -p <pid>`, then `kill <pid>`), wait for the lease window or run `review-run reconcile`; the run reaches a terminal state and `reconcile` reports it. On macOS the dead holder must be seen as dead by H4 (otherwise it falls back to expiry, 5 minutes). |
| H9 | `cron` | human | `review-run cron install --dry-run` prints the five-line block. Then `review-run cron install`, `crontab -l` shows it, `review-run cron uninstall` removes it. On a Mac where `crontab` is protected, macOS may ask for Full Disk Access for the terminal app (System Settings, Privacy & Security, Full Disk Access): record the prompt and the exit code of `review-run cron install` before and after granting it. Expected without the grant: exit 12 `failed`, `lower_failed`, never a partial write. |
| H10 | Session sandbox (Claude Code's own `sandbox-exec`) | human | After H5, `review-run show <run> --json` and the run's warnings: a lowered or missing session sandbox is a loud warning, never silent. Record what `show` prints about the sandbox and what `claude-session status <session> --json` reports. |
| H11 | Interactive mode | human | `tmux new -s rr`; in it `review-run run <pr> --mode interactive`. A window opens, the review finishes, the run is `done` with `skill_checked: false` and the warning `skill_unchecked`. Record the terminal (Terminal.app or iTerm2 version). |
| H12 | `tui` | human | `review-run tui` in `tmux` and in a plain terminal: the table draws, `q` quits, the terminal is restored (`stty -a` equals the value before). |
| H13 | `skipped(sandbox_unsupported)` | human | With `sandbox: required` and `run_pr_code` set for a repository, `review-run run <pr>` ends `done` and `show` prints the code run as `skipped(sandbox_unsupported)`. With `sandbox: preferred` the command runs unsandboxed with the warning `sandbox_lowered` (see H14). |
| H14 | Unsandboxed code run limits | human | Only with a throwaway repository: under `preferred`, a command that calls `setsid` can outlive the run (no subreaper on macOS): confirm the documented behavior and record it. Do not run this against a repository you do not control. |

## Blocked (`blocked`)

| # | Item | Why |
| --- | --- | --- |
| B1 | Sandboxed code run on macOS | No Seatbelt profile yet: [#48](https://github.com/agent-workflow-kit/review-run/issues/48). Until then the code run is skipped on macOS and runs unsandboxed only with the user's own `preferred` or `off`. |
| B2 | Every item that runs the CLI | [#152](https://github.com/agent-workflow-kit/review-run/issues/152): the CLI does not import on macOS (`os.O_PATH`); `prune` also chmods through `/proc/self/fd`. |

## Process identity on macOS

Linux builds `<pid>:<boot id>:<start ticks>` from `/proc`. On macOS
[procid.py](../src/review_run/procid.py) builds the same text through the gateway (no new
dependency):

- boot part: `/usr/sbin/sysctl -n kern.bootsessionuuid` (a UUID that changes at every boot);
- start part: `/bin/ps -o lstart= -p <pid>` run with `TZ=UTC`, `LC_ALL=C` and a fixed `PATH`,
  parsed as `%a %b %d %H:%M:%S %Y` and stored as UTC epoch seconds.

Semantics are those of Linux: a different boot or start time means a different process (PID reuse
protection); no process means dead (`check` is `False`). The differences: the start time has a
resolution of one second (a PID reused inside the same second of the same boot is not told apart;
macOS assigns PIDs sequentially, so this is not a practical case), and `check` is `None`
(inconclusive, callers fall back to expiry times as before) when `sysctl` or `ps` cannot be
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
| (none) | person at a Mac | H1 to H14 | not run |

Acceptance criteria of #44: the checklist executed on macOS and recorded (open: this file holds
the checklist; the run is the human part); the code run records
`skipped(sandbox_unsupported)` unless `sandbox` is `preferred` or `off` (R9 covers the logic with
fakes; H13 the real run); each failure has its own issue (#152 so far).
