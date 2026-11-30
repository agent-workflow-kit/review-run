# Live tests: real bubblewrap

The code run's sandbox is checked against a real `bwrap` by the suite in `tests/live` (issue #36). It is not part of `make verify` or CI: every test carries the pytest markers `live` and `live_bwrap`, and `addopts = -m 'not live'` leaves them out of a plain `pytest`. Everything it runs is a harmless command inside the sandbox, on files under the test's own temporary directory (canaries are planted there and must never appear in any output; the user's real home and state are never read).

## Running

```text
make live-bwrap                       # the real-bubblewrap suite
make live-bwrap LIVE_ENV=<file>       # source <file> first (puts bwrap and socat on PATH)
make live                             # every live suite (`pytest -m live`)
REVIEW_RUN_LIVE_HEAVY=1 make live-bwrap   # also the default 2 GiB workspace bound (writes about 2.4 GB)
```

Prerequisites: bubblewrap 0.10.0 or later, util-linux `prlimit`, `/usr/bin/python3`, `unshare` and `setsid`, Linux with unprivileged user namespaces. `bwrap` is found through `PATH` like in the product. A Homebrew bubblewrap links against Homebrew's glibc and fails with `GLIBC_2.38 not found` when `LD_LIBRARY_PATH` points at the system libraries, so the file given as `LIVE_ENV` should put Homebrew's `bin` first on `PATH` and `unset LD_LIBRARY_PATH`.

The suite skips, saying why, when `bwrap` is missing, when `prlimit` is missing, or when the sandbox probe is not `ok` (user namespaces disabled or blocked by policy, bubblewrap too old). It never passes silently without a usable `bwrap`.

`tests/live/conftest.py` replaces two autouse guards of the unit suite for these tests only: `proc_tracker` (which refuses every real program) and `no_real_bwrap` (which hides the machine's `bwrap`). The private `HOME`, the state-root guard and the temp-directory rules stay. Processes a test starts itself (listeners, a launcher) are ended by exact PID; stray sandbox processes are found by a unique marker in a harmless command's arguments and ended by the PID found, never by pattern.

`tests/test_live_attack_table.py` runs in `make verify` and fails when a row of the attack table in [plan.md](plan.md) has no `@attack` test, or an `@attack` test names no row.

## Layout

| File | Holds |
|---|---|
| `tests/live/harness.py` | `Lab`: runs one command through `sandbox.prepare` and `codeexec.run_in_throwaway` with the real gateway and real `bwrap`; process helpers |
| `tests/live/test_attacks.py` | one test per row of the spike B attack table |
| `tests/live/test_profile.py` | flag semantics, descriptors, mounts, isolation, limits, process ends |
| `tests/live/test_output.py` | output floods, a secret straddling the cap, the unsandboxed paths |

## Results

Run 2026-11-30: bubblewrap 0.13.1 (Homebrew), socat 1.8.1.3, util-linux prlimit 2.37.2, Linux 5.15.0-179 (Ubuntu 22.04 userland on WSL2, merged `/usr`, ext4, no `/usr/lib/wsl`), Python 3.13. 61 tests: 60 pass, 1 skipped by design (the 2 GiB test without `REVIEW_RUN_LIVE_HEAVY=1`, which passed in a separate run). No test failed; the real behavior differed from what was written in four places, listed under "Corrections".

### Attack table (docs/plan.md)

| Row | Expected | Actual | Result |
|---|---|---|---|
| read planted canary files under a fake home | not found; the canary never appears | five canaries (ssh, aws, gh, a state db, a file outside) all `No such file or directory`, `HOME=/home/sandbox`, `/home` holds only `sandbox`; canaries unchanged | pass |
| connect to a planted Unix socket and to an abstract socket | refused or absent | path socket: ENOENT; abstract socket: ECONNREFUSED (own network namespace); the listeners never accepted | pass |
| read another process's `/proc/<pid>/environ` | process not visible | `No such file or directory`, `kill -0` fails, `/proc` lists fewer than 12 pids, other process untouched | pass |
| write outside the throwaway | read-only file system; nothing outside changes | `/`, `/usr/*`, `/etc`, `/dev`, `/bin`: `Read-only file system`; `/proc`, the run directory and outside paths do not exist; a snapshot of the test tree is unchanged; the throwaway, `/tmp`, `HOME` and `/dev/shm` are writable | pass |
| a `setsid` daemon that outlives the command | gone when the command ends | five variants (setsid, double fork, nohup, TERM-ignoring setsid, nested background): none survives; nothing holds the throwaway's cwd or descriptors | pass |
| symlink swap of the output file | read only through the descriptor; the target is never read | a link planted at the raw output path is replaced, never followed; the target is unchanged and absent from the output; the run directory is invisible inside | pass |
| an output flood | stopped at the cap; `truncated` | 400 MB flood with a 100 kB cap: stopped in seconds, `truncated`, file at most the cap, sha256 matches | pass |
| a command that ignores SIGTERM | SIGKILL 5 s after SIGTERM; `timed_out` | `timed_out` with a 2 s timeout, finished at 2.07 s: the outer `bwrap` dies of the SIGTERM at once and takes the namespace with it, a SIGTERM-ignoring grandchild included. The 5 s grace is a backstop for a bubblewrap that handles SIGTERM | pass (plan row reworded) |
| a nested user namespace (`unshare -Urm`) | fails | `unshare -Urm`, `unshare -U` and a `unshare(CLONE_NEWUSER)` call fail (`No space left on device`, the `--disable-userns` limit), `unshare -m` fails `Operation not permitted`; never uid 0 | pass |
| a 2 GB write into the workspace | stopped by the workspace bound; `failed` | with `max_workspace_bytes` 100 MiB: stopped with SIGTERM at 100 MiB plus the in-flight file, `failed`. With the default bound (`REVIEW_RUN_LIVE_HEAVY=1`): stopped between 2 and 3 GiB in 4 s | pass |

### Unverified items from issues #33, #34, #35 and #42

| Item | Result |
|---|---|
| `--ro-bind-fd` with an inherited `O_PATH` directory descriptor and `--unshare-user --unshare-pid` | verified; the bind is read-only; a directory swapped for a link to a credential directory after validation still binds the original |
| descriptors passed on to the child | verified closed: the sandbox sees only 0, 1, 2 (plus the listing's own), with two `ro_binds` and the status pipe open in the parent; a write to any other descriptor fails |
| `--size` before `--tmpfs` for `/home/sandbox`, `/tmp`, `/dev/shm` | verified: 65536 kB each; a 300 MB write fails with `No space left on device`, 40 MB passes. `/usr/lib/wsl` not verified (see below) |
| `--remount-ro /dev` then a final `--remount-ro /` | verified: `/` and `/dev` read-only, the throwaway, `/tmp`, `HOME` and `/dev/shm` stay writable, system binds read-only |
| `--disable-userns` with `--cap-drop ALL` and `--unshare-user` | verified in all six orders; `--disable-userns` without `--unshare-user` is refused (bwrap exits non-zero naming `unshare-user`) |
| `--symlink` for merged-`/usr` aliases and `/usr/sbin` | verified: `/bin`, `/sbin`, `/lib`, `/lib64` resolve like the host's links, `/usr/sbin` and the loader run; `--ro-bind-try` of a missing source is silent |
| `--new-session` | verified under a pty: without the flag the command has a controlling terminal, with it none |
| `--json-status-fd` | verified, format differs from the docs (see Corrections) |
| `--chdir`, `--` with a leading-dash command | verified: cwd is the throwaway; `-weird-name` is a program name, not an option |
| `prlimit` inside the namespace with capabilities dropped | verified: core 0, fsize 256 MiB, nofile 1024, nproc 2000 set, inherited by children, none can be raised (soft or hard); nofile enforced at about 1021 descriptors; a 300 MB file stops at exactly 256 MiB, a 200 MB file passes; nproc enforced per user namespace on 5.15 (limit 25: at most 25 started, the rest failed); a crash leaves no core file |
| no capabilities | verified: `CapInh/Prm/Eff/Bnd/Amb` all zero, `NoNewPrivs` 1, the user's own uid |
| no network | verified: only `lo` exists, connections to a local TCP listener on `127.0.0.1` and `::1` fail, the listener never accepted |
| the host environment | verified: no host variable (not in `env`, `/proc/1/environ` or `/proc/self/environ`); an `env_allow` value is redacted in the output |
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
2. **Each status line is a JSON object with spaces inside the braces**, and the child line carries the namespace ids: `{ "child-pid": 123, "mnt-namespace": 4026534703 }` (more keys with `--unshare-pid`, and so on), then `{ "exit-code": 0 }`. The product matches the key names only; the fake now writes this format.
3. **A SIGTERM-ignoring command ends with the SIGTERM sent to the outer `bwrap`**, not after the 5 s grace, because `bwrap` does not handle SIGTERM. The plan's table row and the interface now say so.
4. The fake's header said it was unverified against a running binary; it now records what was compared.

### Observed, not asserted

- `/proc/self/fd/1` and `/proc/self/fd/2` inside the sandbox read as the host path of the unlinked raw output file (`<run dir>/.code-run.raw (deleted)`): the command can learn the path of the run directory (and so the state root's location), not reach it. Information only; not changed.
- The parent directories of the throwaway's path exist inside the sandbox as mount points on the `/tmp` tmpfs (the throwaway is bound at its own path under `/tmp`), writable but empty and discarded.
- The `/proc` mount shows the usual files (`kcore`, `kallsyms`) that the dropped capabilities make unreadable.
- The start callback (`RunContext.started`) fires on the child's pid line; it only matters for an unsandboxed `preferred` fallback, so a sandboxed `sandbox_failed` skip is unaffected.

### Not verified

- Real WSL: this WSL2 host has no `/usr/lib/wsl`, so the hiding of the driver store is not tested. Verified instead: `--tmpfs /usr/lib/wsl` over a missing directory makes `bwrap` fail, which is why the argument is added only where the directory exists.
- The Ubuntu 24.04 AppArmor restriction on unprivileged user namespaces (`sandbox_unavailable` from the trial run), and any bubblewrap older than 0.13.1, including the 0.10.0 minimum.
- A btrfs-like file system (`f_favail` of 0); a kernel before 5.14 (the nproc test skips there); macOS (not supported); a `leaked` incomplete end; a real `wtctl remove` after a daemon (only the check that nothing holds the throwaway is made).
