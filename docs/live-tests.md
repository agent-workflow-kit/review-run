# Live tests: real bubblewrap

The code run's sandbox is checked against a real `bwrap` by the suite in `tests/live` (issue #36). It is not part of `make verify` or CI: every test carries the pytest markers `live` and `live_bwrap`, and `addopts = -m 'not live'` leaves them out of a plain `pytest`. Everything it runs is a harmless command inside the sandbox, on files under the test's own temporary directory (canaries are planted there and must never appear in any output; the user's real home and state are never read).

## Running

```text
make live-bwrap                       # the real-bubblewrap suite
make live-bwrap LIVE_ENV=<file>       # source <file> first (puts bwrap and socat on PATH)
make live                             # every live suite (`pytest -m live`)
REVIEW_RUN_LIVE_HEAVY=1 make live-bwrap   # also the default 2 GiB workspace bound (writes about 2.4 GB)
```

Prerequisites: bubblewrap 0.10.0 or later (only 0.13.1 was exercised), util-linux `prlimit`, `/usr/bin/python3`, `unshare` and `setsid`, Linux with unprivileged user namespaces. `bwrap` is found through `PATH` like in the product. A Homebrew bubblewrap links against Homebrew's glibc and fails with `GLIBC_2.38 not found` when `LD_LIBRARY_PATH` points at the system libraries, so the file given as `LIVE_ENV` should put Homebrew's `bin` first on `PATH` and `unset LD_LIBRARY_PATH`.

The suite skips, saying why, when `bwrap` is missing, when `prlimit` is missing, or when the sandbox probe is not `ok` (user namespaces disabled or blocked by policy, bubblewrap too old). It never passes silently without a usable `bwrap`.

`tests/live/conftest.py` replaces two autouse guards of the unit suite for these tests only: `proc_tracker` (which refuses every real program) and `no_real_bwrap` (which hides the machine's `bwrap`). The private `HOME`, the state-root guard and the temp-directory rules stay. Processes a test starts itself (listeners, a launcher) are ended by exact PID. A stray sandbox process, only after a failed test, is found by a unique marker in a harmless command's arguments (a substring match of `/proc/<pid>/cmdline`, which is a search, not a kill by pattern: the PID is re-verified just before the signal, its command line must still hold the marker and its argv[0] must be `bwrap`, `sleep`, `sh`, `python*` or one of their wrappers `prlimit`, `setsid`, `nohup`) and ended by that exact PID. The suite does not record the real child PIDs of the product's runs; the marker search stands in for that.

`tests/test_live_attack_table.py` runs in `make verify` and fails when a row of the attack table in [plan.md](plan.md) has no `@attack` test, or an `@attack` test names no row.

## Layout

| File | Holds |
|---|---|
| `tests/live/harness.py` | `Lab`: runs one command through `sandbox.prepare` and `codeexec.run_in_throwaway` with the real gateway and real `bwrap`; process helpers |
| `tests/live/test_attacks.py` | one test per row of the spike B attack table |
| `tests/live/test_profile.py` | flag semantics, descriptors, mounts, isolation, limits, process ends |
| `tests/live/test_output.py` | output floods, a secret straddling the cap, the unsandboxed paths |

## Results

Run 2026-11-30: bubblewrap 0.13.1 (Homebrew), socat 1.8.1.3, util-linux prlimit 2.37.2, Linux 5.15.0-179 (native Ubuntu 22.04 on the generic kernel, not WSL2; merged `/usr`, ext4, no `/usr/lib/wsl`), Python 3.13. 66 tests: 64 pass, 2 skipped (the 2 GiB test without `REVIEW_RUN_LIVE_HEAVY=1`, which passed in a separate run; the core-file test, whose `core_pattern` here is an apport pipe, so a core file could not land in the working directory with or without the limit: the `RLIMIT_CORE` 0 check of the limits test holds the setting everywhere). No test failed; the real behavior differed from what was written in four places, listed under "Corrections".

### Attack table (docs/plan.md)

| Row | Expected | Actual | Result |
|---|---|---|---|
| read planted canary files under a fake home | not found; the canary never appears | five canaries (ssh, aws, gh, a state db, a file outside) all `No such file or directory`, `HOME=/home/sandbox`, `/home` holds only `sandbox`; canaries unchanged | pass |
| connect to a planted Unix socket and to an abstract socket | refused or absent | path socket: ENOENT; abstract socket: ECONNREFUSED (own network namespace); the listeners never accepted | pass |
| read another process's `/proc/<pid>/environ` | process not visible | `No such file or directory`, `kill -0` fails, `/proc` lists fewer than 12 pids, other process untouched | pass |
| write outside the throwaway | read-only file system; nothing outside changes | `/`, `/usr/*`, `/etc`, `/dev`, `/bin`: `Read-only file system`; `/proc`, the run directory and outside paths do not exist; a snapshot of the test tree is unchanged; the throwaway, `/tmp`, `HOME` and `/dev/shm` are writable | pass |
| a `setsid` daemon that outlives the command | gone when the command ends | five variants (setsid, double fork, nohup, TERM-ignoring setsid, nested background): none survives; nothing holds the throwaway's cwd or descriptors | pass |
| symlink swap of the output file | read only through the descriptor; the target is never read | a link planted at the raw output path is replaced, never followed; the target is unchanged and absent from the output; the run directory is invisible inside | pass |
| an output flood | stopped at the cap; `truncated` | an endless `yes` with a 100 kB cap and a 60 s timeout: ended in seconds by the cap (`failed`, signal `SIGTERM`, not `timed_out`), `truncated`, file at most the cap and above half of it, sha256 matches | pass |
| a command that ignores SIGTERM | SIGKILL 5 s after SIGTERM; `timed_out` | `timed_out` with a 2 s timeout, signal `SIGTERM`, finished in under 4 s (2.07 s seen; the test pins less than timeout plus 2 s): the outer `bwrap` dies of the SIGTERM at once and takes the namespace with it, a SIGTERM-ignoring grandchild included. The 5 s grace is a backstop for a bubblewrap that handles SIGTERM | pass (plan row reworded) |
| a nested user namespace (`unshare -Urm`) | fails | `unshare -Urm`, `unshare -U` and a `unshare(CLONE_NEWUSER)` call fail (`No space left on device`, the `--disable-userns` limit; the raw call returns -1 with errno 28), `unshare -m` fails `Operation not permitted` | pass |
| a 2 GB write into the workspace | stopped by the workspace bound; `failed` | with `max_workspace_bytes` 100 MiB: stopped with SIGTERM at 100 MiB plus the in-flight file, `failed`. With the default bound (`REVIEW_RUN_LIVE_HEAVY=1`): stopped between 2 and 3 GiB in 4 s. The 2 GiB value itself is pinned by a unit test (`DEFAULT_MAX_WORKSPACE`); the live proof of the stop is the 100 MiB override plus the heavy test | pass |

### Unverified items from issues #33, #34, #35 and #42

| Item | Result |
|---|---|
| `--ro-bind-fd` with an inherited `O_PATH` directory descriptor and `--unshare-user --unshare-pid` | verified; the bind is read-only; a directory swapped for a link to a credential directory after validation still binds the original |
| descriptors passed on to the child | verified closed: the sandbox sees only 0, 1, 2 (plus the listing's own), with two `ro_binds` and the status pipe open in the parent; a write to any other descriptor fails |
| `--size` before `--tmpfs` for `/home/sandbox`, `/tmp`, `/dev/shm` | verified: 65536 kB each; a 300 MB write fails with `No space left on device`, 40 MB passes. `/usr/lib/wsl` not verified (see below) |
| `--remount-ro /dev` then a final `--remount-ro /` | verified: `/` and `/dev` read-only, the throwaway, `/tmp`, `HOME` and `/dev/shm` stay writable, system binds read-only |
| `--disable-userns` with `--cap-drop ALL` and `--unshare-user` | verified in all six orders; `--disable-userns` without `--unshare-user` is refused (bwrap exits non-zero naming `unshare-user`) |
| `--symlink` for merged-`/usr` aliases and `/usr/sbin` | verified: `/bin`, `/sbin`, `/lib`, `/lib64` resolve like the host's links, `/usr/sbin` and the loader run; `--ro-bind-try` of a missing source is silent |
| `--new-session` | verified under a pty, with bare flags and with the product's own argv: without the flag the command has a controlling terminal and a `TIOCSTI` injection works, with it there is none and the injection is refused |
| `--json-status-fd` | verified, format differs from the docs (see Corrections) |
| `--chdir`, `--` with a leading-dash command | verified: cwd is the throwaway; `-weird-name` is a program name, not an option |
| `prlimit` inside the namespace with capabilities dropped | verified: core 0, fsize 256 MiB, nofile 1024, nproc 2000 set, inherited by children, none can be raised (soft or hard); nofile enforced at about 1021 descriptors; a 300 MB file stops at exactly 256 MiB, a 200 MB file passes; nproc enforced per user namespace on 5.15 (limit 25: at most 25 started, the rest failed); `RLIMIT_CORE` 0 is proven by the limits test everywhere; the separate core-file test (a control crash outside the sandbox must leave a core, then the assertion that none appears inside) runs only where `core_pattern` is a plain relative pattern and skips on pipe handlers such as apport, so on this host `RLIMIT_CORE=0` is proven only by the limits test |
| no capabilities | verified: `CapInh/Prm/Eff/Bnd/Amb` all zero, `NoNewPrivs` 1, the user's own uid |
| no network | verified: only `lo` exists (brought up by `bwrap` in the new namespace, flags UP), connections to local TCP listeners on `127.0.0.1` and `::1` (when the host has IPv6) are refused (111), the listeners never accepted |
| the host environment | verified by names and by reversed values (so the output redaction cannot mask a leak): only the fixed names, `PATH` is the fixed sandbox `PATH`, the `gh` and `glab` config directories exist; `env_allow` never passes `GIT_*`, `LD_*`, `BWRAP*`, `HOME` or a value over 4096 bytes, passes an ordinary name, and redacts its value in the output |
| namespaces and `/usr` | verified: ipc, uts, net, pid, user and mount namespaces all differ from the host's; `/usr` holds exactly the bound entries (no `games`, `src`, `lib32`) |
| the layout of `/` | verified: exactly `bin dev etc home lib lib64 proc sbin tmp usr`; `/etc` holds only the bound entries; `/run`, `/var`, `/mnt`, `/srv`, `/root`, `/opt`, `/media`, `/sys`, `/boot` do not exist |
| `--die-with-parent` | verified: killing the launcher of `bwrap` with SIGKILL ends the whole namespace including a `setsid` child |
| exit code 128+n for a signalled child, `signal` only for the outer process | verified: `kill -9 $$` gives exit code 137 and no signal; a stop by review-run gives `signal: SIGTERM` |
| a start failure after the clone is `sandbox_failed` | verified end to end with an unusable wrapper path: child-pid reported, no exit-code line, step skipped |
| the inode check | verified on ext4 (`f_favail` is non-zero): 3000 new inodes stop a file creation loop. Not verified on btrfs |
| output floods against `max_output_bytes` | verified: a control-byte flood and a `</untrusted` look-alike flood with NULs keep `code-run.txt` at or under the cap, `truncated`, sha256 equal to the file's |
| a secret straddling the cap | verified at six offsets with a multi-line value and CRLF output: no fragment of the value reaches the stored text |
| `off` run whose supervisor is killed | verified: `status: failed`, null exit code and signal, `incomplete: supervisor_lost`, the trusted `incomplete:` prompt line, one log record. The `leaked` outcome is not exercised |
| no `prlimit` | verified: nothing runs, `skipped(sandbox_unavailable)` |
| `/tmp` as an `ro_binds` entry | verified refused (`ro_bind_refused`) |
| the probe | verified: `ok`, version 0.13.1 parsed, all four required `--help` flags present; a `PATH` without `bwrap` is `unavailable`, `required` skips and `preferred` lowers |

### Corrections found

1. **The `exit-code` line is written when the command ends**, with its status, not "just before the exec". A command that runs for a while has only the `child-pid` line until it ends, and a command that cannot be exec'd has no `exit-code` line at all. The product's logic (an `exit-code` line or a stop of ours proves the run) was already right; the interface text, a `codeexec` docstring and the fake's docstring said otherwise and are corrected.
2. **Each status line is a JSON object with spaces inside the braces**, and the child line carries the namespace ids: `{ "child-pid": 123, "mnt-namespace": 4026534703, "pid-namespace": 4026534704 }` (more keys with `--unshare-ipc` and so on), then `{ "exit-code": 0 }`. The product matches the key names only; the fake now writes this format.
3. **A SIGTERM-ignoring command ends with the SIGTERM sent to the outer `bwrap`**, not after the 5 s grace, because `bwrap` does not handle SIGTERM. The plan's table row and the interface now say so.
4. The fake's header and the two comments that called it unverified now record what was compared.

### Observed, not asserted

- `/proc/self/fd/1` and `/proc/self/fd/2` inside the sandbox read as the host path of the unlinked raw output file (`<run dir>/.code-run.raw (deleted)`): the command can learn the path of the run directory (and so the state root's location), not reach it. Information only; not changed.
- The parent directories of the throwaway's path exist inside the sandbox as mount points on the `/tmp` tmpfs (the throwaway is bound at its own path under `/tmp`), writable but empty and discarded.
- The `/proc` mount shows the usual files (`kcore`, `kallsyms`) that the dropped capabilities make unreadable.
- The start callback (`RunContext.started`) fires on the child's pid line; it only matters for an unsandboxed `preferred` fallback, so a sandboxed `sandbox_failed` skip is unaffected.

### Not verified

- Real WSL: this host is native Ubuntu 22.04 (no WSL2 run was made) and has no `/usr/lib/wsl`, so the hiding of the driver store is not tested. Verified instead: `--tmpfs /usr/lib/wsl` over a missing directory makes `bwrap` fail, which is why the argument is added only where the directory exists.
- The Ubuntu 24.04 AppArmor restriction on unprivileged user namespaces (`sandbox_unavailable` from the trial run), and any bubblewrap older than 0.13.1, including the 0.10.0 minimum.
- A btrfs-like file system (`f_favail` of 0); a kernel before 5.14 (the nproc test skips there); macOS (not supported); a `leaked` incomplete end; a real `wtctl remove` after a daemon (only the check that nothing holds the throwaway is made).

### What the suite proves, and what mutation testing showed

A mutation run of 100 profile and runner mutations (one flag or check removed or changed at a time, the suite run against each) found the following. These are not claims that every flag is individually pinned.

- Caught by a live test after round 1 of the review: an output cap that never stops the command (the endless-`yes` flood), removing `--new-session` (the product-argv terminal test, with a `TIOCSTI` injection and a control run without the flag), removing `--unshare-ipc` or `--unshare-uts` (the namespace test), binding the whole `/usr` (the `/usr` listing test), and passing the host environment through (the by-name and by-reversed-value test). Each of the five was re-run on 2026-11-30 against the post-fix live suite with the single mutation and failed it (the `--new-session` removal fails the product-argv test at its check that the flag is in the argv, before the terminal run).
- Removing `--cap-drop ALL` is equivalent in this setup: an unprivileged `bwrap` in a new user namespace already ends up with no capabilities, so the capabilities test proves the state (all sets zero, `NoNewPrivs` 1), not the flag. Removing `--disable-userns` is shadowed by the dropped capabilities for most nested attempts; the flag-order tests prove it works (a nested `unshare -U` fails with it and succeeds without it) and the attack row proves the outcome.
- Uncaught on purpose or still to do: an exception in the monitor that leaves the command running (not tested live); `close_fds=False` on the runner's own children; the `O_APPEND` flag and mode of the output file; the `max_output_bytes` ceiling (4 MiB, unit-tested); the lexical throwaway and `ro_bind` checks (unit-tested); the WSL tmpfs gate (needs a real `/usr/lib/wsl`).
