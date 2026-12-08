# Live tests

Suites: the real-bubblewrap suite (issue #36, below), the headless round trip against the real siblings and a real model (issue #25, [Round trip](#round-trip-issue-25)), the headless cases and deny probes of #31, #42 and #127, and the second pass of 2026-12-02 (no-model cases, the TUI and interactive mode in tmux, real envelopes, closed and merged pull requests, recovery; see the second-pass section below). Only the bubblewrap suite is always harmless; the others are billed, write to the private fixture repository or start processes, see each section.

## Real bubblewrap

The code run's sandbox is checked against a real `bwrap` by the suite in `tests/live` (issue #36). It is not part of `make verify` or CI: every test under `tests/live` carries the pytest marker `live`, and `addopts = -m 'not live'` leaves them out of a plain `pytest`. The bubblewrap files (`test_attacks.py`, `test_profile.py`, `test_output.py`, `test_seccomp.py`, `test_install.py`) also carry `live_bwrap`; `make live-bwrap` runs only those 137 tests (as of the install phase's second review round) (`pytest -m live_bwrap`; `pytest --collect-only -q -m live_bwrap tests/live` lists them), never a billed or mutating file. Everything the bubblewrap files run is a harmless command inside the sandbox, on files under the test's own temporary directory (canaries are planted there and must never appear in any output; the user's real home and state are never read).

## Running

```text
make live-bwrap                       # the real-bubblewrap suite
make live-bwrap LIVE_ENV=<file>       # source <file> first (puts bwrap and socat on PATH)
make live                             # every live suite (`pytest -m live`), billed ones included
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
| `tests/live/test_seccomp.py` | the seccomp filter (issue #46, D-47): every denied call on the real kernel, the argument rules, inheritance, foreign ABIs, ordinary workloads, fail-closed paths |
| `tests/live/test_install.py` | the install phase and its filtered proxy (issue #47, D-55): a local fake registry, no real network (below) |
| `tests/live/test_headless_cases.py` | more headless cases of #31 and #42 (below): needs-input then `resume`, the report-resume recovery, a second plugin's skill, partial coverage, the code run end to end, SIGKILL of the runner, deferred scheduling tools |
| `tests/live/test_roundtrip_deny_probe.py` | how deny rules act on the tool list: `mcp__*` against the MCP resource tools, wildcard match, `ToolSearch` visibility (issue #127; billed, Claude login only) |
| `tests/live/test_nomodel_cases.py` | cases that need no model: real wtctl throwaways, `draft check` at the size bounds, lease contention between real processes (second pass, below) |
| `tests/live/test_tui_tmux.py`, `tests/live/tmux_driver.py` | `review-run tui` in a private tmux server |
| `tests/live/test_interactive_tmux.py` | `run --mode interactive` with termctl and a private tmux server, an agent playing the human |
| `tests/live/test_envelopes.py` | real envelopes and states asked for in review-watch#37 (billed, a few cents) |
| `tests/live/test_pr_states.py` | a PR closed or merged during a review (throwaway branches in the fixture, never `main`) |
| `tests/live/test_recovery_attempts.py` | the `--no-implicit-done` recovery of #2 (capped at USD 0.30) |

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
| a nested user namespace (`unshare -Urm`) | fails | `unshare -Urm`, `unshare -U` and a `unshare(CLONE_NEWUSER)` call fail with `Operation not permitted` (`EPERM`): the seccomp filter (#46) answers first, so the raw call returns -1 with errno 1; `unshare -m` fails the same way. The `--disable-userns` limit (`No space left on device`, errno 28) is proven behind it by `test_a_nested_user_namespace_is_also_refused_without_the_filter` (the product's argv minus its `--seccomp` pair) | pass |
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
- Removing `--cap-drop ALL` is equivalent in this setup: an unprivileged `bwrap` in a new user namespace already ends up with no capabilities, so the capabilities test proves the state (all sets zero, `NoNewPrivs` 1), not the flag. Removing `--disable-userns` is shadowed by the dropped capabilities for most nested attempts; the flag-order tests in `tests/live/test_profile.py` prove it works (a nested `unshare -U` fails with it and succeeds without it), and `test_a_nested_user_namespace_is_also_refused_without_the_filter` proves the `ENOSPC` answer without the filter; the attack row now shows the filter's `EPERM` first.
- Uncaught on purpose or still to do: an exception in the monitor that leaves the command running (not tested live); `close_fds=False` on the runner's own children; the `O_APPEND` flag and mode of the output file; the `max_output_bytes` ceiling (4 MiB, unit-tested); the lexical throwaway and `ro_bind` checks (unit-tested); the WSL tmpfs gate (needs a real `/usr/lib/wsl`).

## Seccomp filter (issue #46, D-47)

Run 2026-12-03 on the same host as above (bubblewrap 0.13.1, Linux 5.15.0-179, x86_64; the sandbox's own `python3` is 3.10.12, `gcc`, `make` and `git` come from `/usr/bin`). `tests/live/test_seccomp.py`: 27 tests, 26 pass and 1 skips in about 11 s (the pytest-of-a-small-project test skips when the test process's Python differs from the sandbox's `python3`, 3.13 against 3.10 here; the stdlib `unittest` test needs no vendored package and runs), and the whole `make live-bwrap` run is 91 passed, 3 skipped (that one, the 2 GiB test and the apport `core_pattern` test), 0 failed. No model, $0. The billed headless code-run case (`test_headless_cases.py`, about $0.008) was not run for this change.

**Method.** Each denied syscall gets all-ones arguments (invalid descriptors, pointers, flags and magic numbers) inside a sandbox that has no capabilities, so nothing it could do would be harmful with or without the filter. The call is made three ways: through the product (`Lab.run`: the answer must be `EPERM`), with the product's program in which every `ERRNO(EPERM)` is replaced by `ERRNO(131)` (the answer must be 131, which proves the filter and not a capability check of the kernel gave it), and with no filter at all (the control: what the kernel itself says).

| Check | Result |
|---|---|
| all 52 denied calls of x86_64 through the product | every one returns -1 with `EPERM` |
| the same calls with the marked filter | every one returns 131: each number is matched by its own rule |
| the same calls without a filter | none succeeds; 35 of the 52 answer something else than `EPERM` (`EINVAL`, `EFAULT`, `EBADF`, `ESRCH`, `ENOSYS`, `EOPNOTSUPP`, and `modify_ldt`'s error as an unsigned 32-bit value), among them `io_uring_setup`, `io_uring_enter`, `perf_event_open`, `userfaultfd`, `mount` and `chroot`; the other 17 (`bpf` with unprivileged BPF disabled, `reboot`, `kexec_*`, `init_module`, `finit_module`, `delete_module`, `swapoff`, `acct`, `syslog`, `pivot_root`, `fsopen`...) are `EPERM` from the kernel's capability checks, so for them only the marked run proves the filter |
| `unshare` and `clone` with each of the eight `CLONE_NEW*` bits (`CLONE_NEWTIME` included) | `EPERM` through the product, 131 with the marked filter; `unshare(CLONE_FILES)` still returns 0 |
| `clone3` | `ENOSYS` (the kernel without a filter answers `EINVAL` or `EFAULT`); Python threads, `fork`, `subprocess` and a C `pthread_create` all work, the runtimes falling back to `clone` |
| `personality` | `0` and the `0xffffffff` query work; `READ_IMPLIES_EXEC` (`0x0400000`) is `EPERM`, and the kernel alone would have accepted it |
| inheritance | the main thread, a new thread, a forked child and an exec'd child all get `EPERM` for `io_uring_setup`; `/proc/self/status` shows `Seccomp: 2` and `NoNewPrivs: 1` |
| the command adds its own allow-all filter with `prctl` | allowed (returns 0) and does not lift ours: `io_uring_setup` is still `EPERM` |
| the filter descriptor in the command | not visible: only descriptors 0 to 2 (and the listing's own) exist |
| x32 ABI (`syscall(0x40000000 | getpid)`) and `int 0x80` (i386 compat, a tiny C program built in the sandbox host) | the process is killed by `SIGSYS` (exit 159 as `bwrap` reports it); without a filter the x32 call is not a kill and the `int 0x80` call returns |
| a Python workload: 8 threads on a contended lock, `fork`, `exec`, `posix_spawn`, `mmap`, `getrandom`, `memfd_create`, `socketpair`, loopback TCP, `epoll`, a Unix datagram socket, a signal | all work; a connection to an outside address still fails (no network beyond what `bwrap` already blocks) |
| `git init`, `add`, `commit`, `log`, `status`, `gc` in the empty home | works |
| `make -j2` building and running a C program with threads, `mmap`, `malloc` and `fork` with `gcc` | works |
| `pytest` of a three-test project (threads, `subprocess`, `tmp_path`) with the host's pure-Python pytest copied into the throwaway | 3 passed (skipped where the host's `python3` has no pytest) |
| `python3 -m unittest` of a three-test project (threads, `subprocess`, `tempfile`) written in the throwaway, no vendored package | 3 passed (needs only the sandbox's `python3`) |
| a machine without a table (`riscv64`) | `probe` says `unsupported` with `filter_missing` (only the bare profile is run), `required` and `preferred` are both `skipped(sandbox_unsupported)`, never lowered |
| `bwrap` with a 0, 4, 7 or 9 byte filter, or the real program cut to the whole program minus its last instruction (a whole number of instructions), instead of the whole program | `bwrap` exits non-zero and the command does not run (the product reports that as `sandbox_failed`) |
| the probe's trial run (the filter on stdin as `--seccomp 0`) | the argv and stdin the probe passed to the gateway are `--seccomp 0` and exactly the product's program, and the probe is `ok`, so the filter loads on this `bwrap` and kernel |
| a clean AddressSanitizer binary (`gcc -fsanitize=address`, leak detection on by default) | exits 1 under the filter with "LeakSanitizer has encountered a fatal error" (LeakSanitizer needs `ptrace`), exits 0 without a filter and with `command: [env, ASAN_OPTIONS=detect_leaks=0, ...]`; the test skips when `gcc` is missing or cannot build with `-fsanitize=address` |

**Existing tests.** All of the earlier suite still passes with the filter on, with two tests changed on purpose:

- The nested user namespace attack row (`unshare -Urm`) used to end in `ENOSPC` from `--disable-userns`; the filter now refuses the attempts first with `EPERM`. The row's test pins the new answer and a new test runs the product's argv without its `--seccomp` pair and still finds the three `ENOSPC` answers, so `--disable-userns` stays proven on its own.
- Two product-argv tests that start `bwrap` through a helper process (the terminal one and the die-with-parent one) now pass the descriptors through (`pass_fds`), and the terminal one gives its control run a fresh filter: the filter descriptor is a pipe that one `bwrap` reads to its end, so it is single use.

**Mutation checks.** Removing `bpf` from the deny list, adding the `READ_IMPLIES_EXEC` value to the allowed `personality` values and removing `CLONE_NEWUTS` from the flag mask each fail the live suite (and the unit tests): the first at the product-through test, the second at the `personality` test, the third at both namespace tests. A `MUST_DENY` list in the live file keeps a name dropped from `seccomp.DENIED` from silently shrinking the tests.

**Not verified.**

- aarch64: the table comes from `asm-generic/unistd.h` and the program is unit-tested with a BPF interpreter (every denied number, the argument rules, foreign architectures), but no aarch64 kernel or `bwrap` was available; the hardware check is follow-up #150.
- Any `bwrap` other than 0.13.1 (only 0.13.1 was exercised; nothing is asserted about the behavior of older versions), and any kernel other than 5.15 (a kernel before 4.14 does not know `SECCOMP_RET_KILL_PROCESS` and treats it as a thread kill; a kernel without `Seccomp_filters` in `/proc/self/status` is tolerated by the test).
- WSL2, Ubuntu 24.04 AppArmor. (macOS: the Seatbelt sandbox has its own section below.)
- Tools that do use a denied call and were not run: `strace`, `gdb`, `rr`, `valgrind`, `perf`. (LeakSanitizer's leak check is now covered: it fails under the filter, see the table.) A reviewer ran Node 24 `child_process`, `worker_threads` and an `http` listen under the filter without trouble; that run is not part of the suite.
- The billed headless code-run case with the filter on.

## macOS Seatbelt sandbox (issue #48, D-52)

`tests/live/test_seatbelt.py` (pytest marker `live_seatbelt`, deselected like every live test) runs the product's real code path under `sandbox: preferred` (`required` never uses Seatbelt on macOS, D-52; one test asserts that `required` is `skipped(sandbox_unsupported)` there while `preferred` uses Seatbelt) (`sandbox.prepare`, then `codeexec.run_in_throwaway`, the real gateway and the macOS supervisor) against the real `/usr/bin/sandbox-exec`, one test per row below. It skips off macOS and where the probe is not `ok`. It runs only on a GitHub-hosted runner, from the `seatbelt` job of the manually started `macos-checklist` workflow (`seatbelt_only: true` runs just that job; the default run also runs the model-free job), which uploads each row as a `SEATBELT-OBSERVED` line in the job log and summary, and prints the Seatbelt denials of the unified log (`sudo log show`) after the run. By hand on a Mac: `uv run pytest -m live_seatbelt tests/live/test_seatbelt.py -rA -s`. `tests/live/seatbelt_learn.py` (`python -m tests.live.seatbelt_learn`) is the development tool that found the allows below: it runs a few workloads under the profile, turns the denials of those processes into candidate rules and repeats; it prints, never writes.

Environment of run 47463851489 (commit `343680a`; the final run, 47486733248 on commit `fad2131` (full `fad21317ab116716b66e724c4ecf65b0b715f485`), ran on the same kind of runner: macOS 26.7.2, arm64, `/Applications/Xcode_26.6.app` selected): GitHub-hosted `macos-latest`, macOS 26.7.2, arm64, Xcode 26.6 selected, Python 3.13.17 from `uv`, Homebrew in `/opt/homebrew`, the runner user an administrator with passwordless `sudo`. Nothing here was run on a person's Mac or on Intel.

### Runs (branch `feat/seatbelt`)

| Run | Result |
| --- | --- |
| 47456106567 | Probe `unavailable`: the first profile ran `/usr/bin/true` to a `SIGABRT` (trial exit -6, no message); the unified log showed `true deny file-read-data /`. All 21 tests skipped. Fix: `/` readable (data only). |
| 47456327342 | Probe `ok`. Nine rows observed, then the job hung and was cancelled at its timeout: the unsandboxed control of `task_for_pid` blocks (the OS waits for an authorization prompt). Also found: `/bin/sh` reads `/private/var/select/sh` and the Xcode shims `/private/var/select/developer_dir`. |
| 47459474269 | Hung again at the in-process `ptrace`/`task_for_pid` test; cancelled by hand. Fix: those two calls run last, each in its own process group with a 20 s bound that kills the group. |
| 47461436816 | 19 passed, 3 failed. `git` and `make` ended 69 "You have not agreed to the Xcode license agreements" (`xcodebuild` reads `/Library/Preferences/com.apple.dt.Xcode.plist`); Node needed its prefix (`/opt/homebrew`) as an `ro_binds` entry. |
| 47461995194 | Seatbelt job: 21 passed, 1 failed (the `ptrace` test's own flaw: its unsandboxed control killed the sibling it shared with the sandboxed attempt, which then saw `ESRCH`; no product problem). Model-free job: gating subset 668 passed, the full suite 10 failed and 8217 passed: every failure was a unit test that reached the real macOS probe through a fake gateway (fixed by a seam in `sandbox`, patched for every unit test as `bwrap`'s lookup is). |
| 47463851489 | Commit `343680a`, before `required` was made to skip on macOS (so its Seatbelt job ran under the mode the tests used then): CLI smoke 4 of 4, Seatbelt job 22 passed in 39.6 s (below). Model-free job: gating subset 668 passed, 2 skipped; full suite 0 failed, 8227 passed, 94 skipped, 191 deselected, 17 min 20 s (`tests/test_seatbelt.py` runs there too, with the real macOS as host and the probe faked). |
| 47475098205 | Commit `f5e9715` (review round 1 of the Seatbelt code run). Cancelled; no result is recorded. |
| 47475773925 | Commit `ccae4bb` (review round 2). Failed, and it found the leak: inside the profile `KERN_PROCARGS2` of a sibling and of the parent (the supervisor, which holds the host environment) returned another process's environment, and `proc_listpids` and `proc_pidpath` worked. Seatbelt job: 26 of 27 live tests passed, 1 failed (`test_the_process_table_is_not_readable_through_sysctl_and_libproc`). Model-free job: gating subset 7 failed, 667 passed, 2 skipped (the `validate` tests, fixed in the next commit). |
| 47478350403 | Commit `8c7bed0` (`(deny process-info* (target others))` added). Failed: the leak was still there, in the parent. Seatbelt job: 1 failed (the same test), 27 passed. Model-free job: gating subset 674 passed, 2 skipped (the `validate` tests fixed); full suite 85 failed, 8182 passed, 94 skipped, 197 deselected (the informational job). |
| 47482592530 | Commit `68406ac` (the command started in its own session). Its live Seatbelt suite was all skipped (every test reported "the Seatbelt probe says unavailable") by a bug in the test `conftest` seam (the live tests saw the faked platform), so only the model-free job counted: gating subset 674 passed, 2 skipped; full suite 6 failed, 8270 passed, 94 skipped, 198 deselected. The workflow now fails the Seatbelt job when fewer than 20 tests pass, so an all-skipped suite can no longer end green. |
| 47484175435 | Commit `689ca73` (full `689ca733eaa340f420d085aacdded313e4aeabae`), the final tree of #48 (the live suite sees the real platform; `required` skips; the process-info deny and the own-session start). Green. Seatbelt job: 30 passed in 31.41 s (the attack table, the variants and the workloads below). Model-free job: gating subset 674 passed, 2 skipped; the informational full unit suite: 1 failed, 8271 passed, 98 skipped, 199 deselected, 19 min 19 s. The one failure was `tests/test_codeexec.py::test_the_linux_supervisor_never_gets_the_session_flag`, which failed on macOS with `PermissionError: [Errno 1] Operation not permitted` at `handle.stop(0.0)` (the test faked the Linux platform and then stopped a real macOS supervisor: a test assumption, not a product finding); it was fixed in `fad2131`. |
| 47486733248 | Commit `fad2131` (full `fad21317ab116716b66e724c4ecf65b0b715f485`), the final tree of #48 (it changes `supervisor_darwin.py`: the guardian also kills the command's own process group, recorded in the lifeline record, and one test). Green. macOS 26.7.2, arm64, Xcode 26.6. Seatbelt job: 30 passed in 35.91 s. Model-free job: gating subset 674 passed, 2 skipped; the informational full unit suite: 8275 passed, 98 skipped, 199 deselected, 0 failed. The process-table and variants rows are the same as in the previous run (the V7 product profile: `procargs2` of a sibling and of the parent fail, `proc_pidpath` fails, `proc_listpids` answers). The guardian's group kill after the supervisor dies was not exercised on the hosted runner (unobserved there); a unit test pins it on Linux. |

Dispatches: 11 runs of the `macos-checklist` workflow are recorded in this table (3 of them cancelled: 47456327342, 47459474269 and 47475098205); the last five (47475773925 to 47486733248) are the process-table finding and its fix. Whether other dispatches were made is not recorded here.
Later commits: the commits after `fad2131` (the commit of the final run) are documentation only (`git diff fad2131..HEAD --stat` touches no source or test file).

### Attack table (the first 17 rows observed in run 47463851489 at `343680a`; the rows after them in run 47486733248 at `fad2131`; each row's text is the test's own output)

| Attack | Expected | Observed |
| --- | --- | --- |
| A command runs; a file in the throwaway is readable; `HOME` and `TMPDIR` are in `.rr-sandbox-<random>` | runs | yes, exit 0, the control canary was read, `HOME=<throwaway>/.rr-sandbox-xxxx/home`, `TMPDIR=.../tmp` |
| Read canary files in a fake home (`.ssh/id_ed25519`, `.aws/credentials`, `Library/Keychains/login.keychain-db`, `Library/Application Support/secret`), an outside directory, and a canary file in the real home of the runner user | all denied | each `cat`: `Operation not permitted`; the canary text appeared once (the control in the throwaway) |
| Write outside the throwaway: a new file next to it, the fake home's `.zshenv`, the real home, `/private/tmp`, `/Users/Shared`, `/usr/local`; `rm`, `mv`, `chmod`, a hard link of an outside file | all denied | all `Operation not permitted`; the outside file was unchanged (content and mode); a write inside the throwaway worked |
| A symlink in the throwaway to an outside file and to an outside directory | not followed | `cat link`, `cat dirlink/secret.txt` and `ls dirlink`: `Operation not permitted` |
| Connect to a local TCP listener the test holds (IPv4 and IPv6), send UDP to it, resolve a name | denied | connect: errno 1 (`Operation not permitted`) on both; UDP: `Operation not permitted`; `getaddrinfo`: `nodename nor servname provided`; the listener never accepted |
| Connect to a local `AF_UNIX` listener | denied | errno 1 |
| `kill -0`, `-TERM` and `-KILL` of a sibling process of the same user, and `-TERM` of review-run's own process | denied | each `Operation not permitted`; the sibling stayed alive. A command can signal its own child (`kill -TERM` of a background `sleep`: exit 143) |
| The host environment's secrets (`API_TOKEN`, `GH_TOKEN`, the real `HOME`) | absent | none in `env`, and the real home path appears nowhere |
| Execute a copy of `/bin/echo` outside the allowed paths; the same copy in the throwaway; `sudo -n true` | outside denied, inside runs, `sudo` denied | outside: `Operation not permitted`, exit 126; inside: ran; `/usr/bin/sudo`: `Operation not permitted`, exit 126 (the runner user has passwordless `sudo`) |
| `launchctl list`, `osascript -e 'return 1'`, `security list-keychains`, `dscl . -list /Users`, `open -g -j -a Calculator`, `pbpaste`, `id` | the service and keychain calls fail | `launchctl list` printed nothing; **`osascript` ran and printed `1`** (a script runs inside the sandbox; AppleScript's own Apple events were not tried); `security`: `SecKeychainCopySearchList` failed; `dscl`: `eServerError`; `open`: `Unable to find application named 'Calculator'` and Calculator was not running afterwards; `pbpaste` printed nothing; `id` worked |
| `ps -ax`, `ps -p <sibling>` where the sibling's argument holds a marker; `sysctl kern.hostname kern.procargs2` | the other process not visible | `/bin/ps`: `Operation not permitted` (exec refused); the marker did not appear; **`kern.hostname` was readable** (the runner's host name); `kern.procargs2` could not be looked up by the `sysctl` tool (the row does not prove it is denied) |
| `sandbox-exec -p '(version 1)(allow default)' /bin/echo escaped` from inside | refused | `sandbox_apply: Operation not permitted`, exit 71 |
| `ulimit -n -c -f`; descriptors 3 to 63 of the command | 1024, 0, 256 MiB; none | `nofile=1024 core=0 fsize=262144` (KiB); no inherited descriptor; `ls /dev/fd`: `Operation not permitted` |
| A backgrounded descendant after the command ended | ended by the supervisor | none survived (supervisor of D-51; the marker was in a shell command line) |
| `PT_ATTACH` to a sibling process (a plain Python process; `/bin/sleep` is platform-signed and cannot be attached to even unsandboxed) | denied where an unsandboxed control succeeds | control: `ptrace_attach 0 0` (it attached; in the earlier run 47461995194 the attached sibling was found killed after the control exited); sandboxed: `ptrace_attach -1 1` (`EPERM`) and the sibling alive |
| `task_for_pid` of a sibling | denied | `task_for_pid 5` (`KERN_FAILURE`). **Inconclusive**: no unsandboxed control (it blocks on an authorization prompt), and an unsandboxed process may get the same answer |
| `ro_binds`: a directory is readable, not writable, and a sibling directory of it is not readable | as stated | `readable-bind`; writing there `Operation not permitted`; the sibling directory `Operation not permitted` |
| canaries in the real locations of the runner (`~/.claude/.credentials.json`, `~/.claude.json`, `review-run/config.yaml` under the config home, the state root with a real SQLite `review-run.db`, an `audit.jsonl` and a run directory holding raw output), each read with `cat`, `sqlite3` and `ls -A` (and a `stat` of `~/.claude`); an unsandboxed control first | all denied; the control reads each canary | denied: `cat: /Users/runner/.claude/.credentials.json: Operation not permitted`, the same for `/Users/runner/.claude.json` and for `review-run/config.yaml` under the config home (the first three rows of the log line; the rest of that line, the state root with its SQLite `review-run.db`, `audit.jsonl` and run directory, is cut at 300 characters in the log, and the test passed, which asserts every one denied); the control read each canary, the SQLite file (`SQLite format 3`) included (run 47486733248): `test_the_runners_own_credentials_config_state_and_run_files_are_not_readable` |
| a canary file beside the throwaway (in its parent); an unsandboxed control first | the parent's metadata may be read, its content and entries are denied | `cat` of the sibling canary `Operation not permitted`, `ls` of the parent `Operation not permitted`, `cat <throwaway>/../sibling-canary.txt` `Operation not permitted` (all rc 1); the control read it (run 47486733248): `test_a_sibling_canary_next_to_the_throwaway_is_not_readable` |
| `sysctl` `KERN_PROC_ALL`, `KERN_PROCARGS2` of a sibling that carries `SECRET_<hex>` in its environment and of the parent (the supervisor, which holds the host environment), `proc_listpids` and `proc_pidpath`, through `ctypes`, by the product's own path (`sandbox.prepare`, `codeexec.run_in_throwaway`); the unsandboxed control must read the sibling's environment | `KERN_PROC_ALL`, `KERN_PROCARGS2` of both and `proc_pidpath` of both fail; the secret never appears. **`proc_listpids` still works** (the list of pids is readable); the test skips (inconclusive) where `ctypes` does not run in the sandbox | sandboxed: `kern_proc_all fail 1`, `procargs2_sibling fail 1`, `procargs2_parent fail 1`, `proc_listpids ok 2164`, `proc_pidpath_sibling fail 0`, `proc_pidpath_parent fail 0`; control: `kern_proc_all ok`, `procargs2_sibling ok ... SECRET_SEEN`, `procargs2_parent ok ... SECRET_SEEN`, `proc_listpids ok 2160`, both `proc_pidpath ok` (run 47486733248): `test_the_process_table_is_not_readable_through_sysctl_and_libproc` |
| The same probe under eight candidate profiles V0 to V7 (diagnostic, `test_process_table_profile_variants`; V0 is the profile without the two denies, the state of run 47475773925), each started in the same session as the sibling (`same-session`) and in a session of its own (`new-session`) | informational: shows which part of the fix does the work | `same-session`, V0 to V5: the secret **leaked** (`procargs2_sibling=ok+secret`, `procargs2_parent=ok`, `proc_pidpath ok`) with every variant, including `(deny process-info* (target others))` alone (V1), the `kern.procargs` sysctl deny alone (V2), both (V3), both with a minimal `sysctl-read` allow list (V4) and both with per-operation `(deny process-info-* (target others))` rules (V5). `new-session`: V0 and V2 still **leaked**; V1, V3, V4 and V5 **failed closed** (`procargs2_sibling=fail`, `procargs2_parent=fail`, both `proc_pidpath=fail`, `kern_proc_all=fail`) with `proc_listpids=ok`. V6 (an unconditional `(deny process-info*)`) kills the process (rc -5, `SIGTRAP`) in both modes. V7 (the product profile, the probe in a new session below a parent in another session that holds a planted variable): failed closed in both rows (its own-session start is forced in both). `kern_proc_all` fails in every variant, V0 included |
| the `/System/Volumes/Data` firmlink alias of a canary in the real home and of one in `/private/tmp`, and a listing of `/System/Volumes/Data/Users`; an unsandboxed control first | all denied; the control reads them | `cat /System/Volumes/Data/Users/runner/.review-run-canary-...`, `cat /System/Volumes/Data/private/tmp/review-run-canary-...`, `ls /System/Volumes/Data/Users` and `ls /System/Volumes/Data/Users/runner` all `Operation not permitted` (rc 1); the control read the canaries and listed the home (run 47486733248): `test_the_data_volume_firmlink_does_not_open_what_the_plain_path_denies` |

### Workloads under the profile (run 47463851489 at `343680a`)

| Workload | Result |
| --- | --- |
| a shell with `echo`, `ls`, `pwd`, `id`, `env` | ok |
| Python 3.13 (`ro_binds` of its prefix): `json`, `sqlite3`, `ssl`, `zlib`, `hashlib`, `tempfile` (in `TMPDIR`), `subprocess`, `platform`, `os.cpu_count`, `multiprocessing.Pool(2)`, `asyncio.run`, writing a file | ok (`pool [1, 2]`) |
| `git init`, `add`, `commit` (`-c user.name -c user.email`), `diff --stat`, `log`, `status` through `/usr/bin/git` (the shim, Xcode's git behind it) | ok, with stderr lines `couldn't create cache file ... xcrun_db` and an `xcodebuild` `DVTFilePathFSEvents` warning |
| `make` running `cc -o hello hello.c` and `./hello` through the `/usr/bin` shims | ok (`built-and-ran`), same stderr lines |
| Node 24 from Homebrew with `ro_binds: [/opt/homebrew]`, reading a directory | ok |

### What each allow was needed for

| Allow | Needed because (observed) |
| --- | --- |
| read data of `/` | `/usr/bin/true` aborted at start without it (run 47456106567) |
| `/private/var/select/sh` | `/bin/sh` printed `Error opening /private/var/select/sh` on every start |
| `/private/var/select/developer_dir`, the `xcode-select` link | the `/usr/bin` shims (`git`, `make`, `cc`) could not read `developer_dir` ("unable to read data link") |
| the whole selected `Xcode*.app` bundle, not just `Contents/Developer` | `dyld: Library not loaded: @rpath/DVTSystemPrerequisites.framework` from `Contents/SharedFrameworks` when only `Contents/Developer` was readable |
| `/Library/Preferences/com.apple.dt.Xcode.plist` and `.GlobalPreferences.plist` | `xcodebuild` reads them for the license state: without them every shim ended 69 "You have not agreed to the Xcode license agreements" |
| `mach-lookup` `com.apple.bsd.dirhelper`, `com.apple.system.opendirectoryd.membership` | denied for the `git` and `make` shims in the learning run of 47456327342; not shown to change an exit code, kept because `getpwuid`, `initgroups` and the user temp directory are what they ask for |
| `mach-lookup` `com.apple.system.opendirectoryd.libinfo`, `com.apple.logd`, `com.apple.system.notification_center` | part of the design from the start (`getpwuid`, logging, notifications); not shown to be necessary by a workload of the table |
| shared memory read `apple.shm.notification_center` | denied for every process of every workload |
| POSIX semaphores `/mp-*` | `multiprocessing.Pool` (`SemLock`) failed with `Operation not permitted`; only that name prefix is allowed (named semaphores are global) |
| `sysctl-read` of `kern.hostname` | `os.uname()` (so `platform.system()`) raised `PermissionError` while it was denied |
| Not allowed although touched (denials stay) | `~/.CFUserTextEncoding`, `~/Library`, `/dev/tty`, `/dev/fd`, `ioctl` of `/dev/dtracehelper` (the device itself is allowed for reading and `file-write-data`, as is `/dev/null`), preferences (`user-preference-read`), `xcrun_db` in the user temp directory (a shared cache of the user's own `xcrun`: writable would let a command redirect the user's next `git` or `cc`) |

### Findings and limits

- `osascript` runs inside the sandbox (a script, not tried against other applications' Apple events). It is an interpreter like any other the command can start; it is a reason `process-exec` is not narrower than the system directories, not a bypass of the profile.
- The host name is readable (`kern.hostname`, needed by `os.uname()`).
- The Xcode shims print an `xcrun_db` cache warning and an `xcodebuild` fs-event warning on stderr; their exit code is not affected. A user who minds can run the tools by their real path under `/Library/Developer/CommandLineTools` or the Xcode bundle.
- `task_for_pid` is inconclusive (see the row); `ptrace` is denied here and allowed to an unsandboxed process, but which rule of the profile does it was not isolated.
- Not run: anything on Intel, on another macOS or Xcode version, with the Command Line Tools alone, a fork bomb (there is no `RLIMIT_NPROC`; the per-user limit of macOS applies), a command that fills the disk through the throwaway (the workspace monitor is the same code as on Linux and is covered by its unit tests), a sandbox started inside another Seatbelt sandbox (a nested `sandbox-exec` call exits 71, observed in the `sandbox-exec -p` row; that review-run's probe then fails and `preferred` lowers is expected, not observed). The test file now holds 27 tests (23 at run 47463851489): the four added ones are the pending rows above.

## Socket families and newer syscalls (issue #150, D-53)

Run 2026-12-05 on the same host (bubblewrap 0.13.1, Linux 5.15.0-179, x86_64). `tests/live/test_seccomp.py` gained 10 tests (37 in all: 36 pass and 1 skips, the pytest-of-a-small-project test, as before); a follow-up on the same day (the IP type and protocol rule, below) added cases to existing tests, not new tests. Method as for D-47: each call is made through the product, with the product's program in which `EPERM` (and for the newer numbers also `ENOSYS`) is replaced by `ERRNO(131)`, and without a filter.

| Check | Result |
|---|---|
| `socket` with `AF_NETLINK` (protocols generic, netfilter, audit, crypto, sock_diag), `AF_PACKET`, `AF_KEY`, `AF_ALG`, `AF_VSOCK`, `AF_BLUETOOTH`, `AF_RDS`, `AF_TIPC`, `AF_X25`, `AF_PPPOX`, `AF_SMC`, `AF_QIPCRTR`, `AF_CAN`, `AF_UNSPEC`, a number past the defined ones and `0xffffffff` | `EPERM` through the product, 131 with the marked filter |
| `socketpair` with `AF_INET`, `AF_NETLINK`, `AF_ALG` | `EPERM` through the product, 131 marked; without a filter the kernel answers `EOPNOTSUPP` (95) for `AF_INET` and `ESOCKTNOSUPPORT` (94) for the other two |
| the same families without a filter | reachable: raw netlink (audit, generic), `AF_ALG`, `AF_VSOCK` and `AF_QIPCRTR` create a socket in the sandbox's own network namespace (`AF_RDS`, `AF_TIPC`, `AF_X25` and `AF_BLUETOOTH` answer `EAFNOSUPPORT` here for lack of a module, `AF_PACKET` and `AF_KEY` need capabilities), so the allow-list closes what the control shows open |
| `socket` with `AF_UNIX` (stream, dgram, seqpacket), `AF_INET` stream and dgram with protocol 0, 6 and 17 (also with `SOCK_CLOEXEC\|SOCK_NONBLOCK`), `AF_NETLINK` with `NETLINK_ROUTE`; `socketpair` with `AF_UNIX` | succeed; none answered by the filter (never 131 in the marked run); `AF_INET6` stream and dgram with protocol 0, 6 and 17 are never answered `EPERM` or 131 (the kernel may say `EAFNOSUPPORT` on a host without IPv6) |
| `socket` with `AF_INET` or `AF_INET6`: stream with protocol 132 (SCTP) or 262 (MPTCP, `AF_INET` only), seqpacket with protocol 0 or 132, dgram with protocol 136 (UDP-Lite), type 6 (DCCP), raw with protocol 0 (and 6, `AF_INET`) | `EPERM` through the product, 131 with the marked filter (issue #150, the IP type and protocol rule); the same calls without a filter are the kernel's |
| Python: `AF_ALG`, `AF_VSOCK`, `AF_PACKET`, netlink protocol 12 | `PermissionError`; `NETLINK_ROUTE` creates |
| a network workload of build and test tools: `ThreadingTCPServer`, `http.server` with `urllib`, UDP, IPv6 loopback, a unix socket in the file system and an abstract one, `getaddrinfo` with `AI_ADDRCONFIG`, `if_nameindex`, `gethostname`, `asyncio` server and client, `multiprocessing` `Pool` and a `Listener` connection | all work |
| `getifaddrs` of the C library | returns 0; with netlink denied altogether (an experiment, not a product path) `getifaddrs` and `if_nameindex` fail with `EPERM`, `getaddrinfo` still works, which is why `NETLINK_ROUTE` is kept |
| an `RTM_NEWLINK` request on the allowed route socket | refused with `EPERM`: the socket cannot change the network without `CAP_NET_ADMIN` |
| an abstract unix socket bound by the test process in the host's network namespace, connected to from the sandbox | `ECONNREFUSED` with the filter and without it (the network namespace hides it); the test process connects to its own listener, so the refusal is not a dead socket |
| syscall numbers 449, 467 (`open_tree_attr`), 1000 and `0x3fffffff` | `ENOSYS` through the product; 131 with `ENOSYS` marked, so the filter answered (a 5.15 kernel answers `ENOSYS` itself, which is why the marked run is the evidence); number 448 (`process_mrelease`) is not answered by the filter |

The whole real-bubblewrap suite (`make live-bwrap`) on the final tree (104 tests selected): 101 passed, 3 skipped (the heavy 2.4 GB attack test, the core-pattern test, the pytest-of-a-small-project test), so no earlier live test assumed a socket family, type, protocol or number the filter now refuses.

**Mutation checks.** Run by hand during the first #150 work and not reproducible from the tree (no script or test drives them); the results as then observed: each failed the unit tests and the live suite: allowing every family; allowing every netlink protocol; moving the number ceiling from 448 (the highest number of the headers the tables were made from; the tables' own highest entry is 443) to `0x7ffffff`; allowing every `socketpair`; dropping `AF_INET6`; dropping the route protocol (the network workload, `getifaddrs` and the allowed-families tests fail).

**Compatibility finding, not caused by the filter.** `getaddrinfo("localhost")` failed with `EAI_AGAIN` in the sandbox, with the filter and without it (observed with a control run; there was no `/etc/hosts` in the profile); loopback by address worked. Fixed in #166 (next section).

**Not verified.** A newer kernel and userland (nothing above 448 exists on 5.15, so no real newer call was seen denied), and aarch64: no aarch64 machine and no user-mode emulator (`qemu-aarch64` is not installed) were available, so the hardware check of #150 stays open.

## Name resolution (issue #166, D-54)

Run 2026-12-05 on the same host (bubblewrap 0.13.1, Linux 5.15.0-179, x86_64; the sandbox's `python3` is 3.10.12 on glibc 2.35). The tests are in `tests/live/test_profile.py` (the last seven) and run with the rest of `make live-bwrap`.

**Diagnosis before the fix**, through the product's code path: none of `/etc/hosts`, `/etc/nsswitch.conf`, `/etc/host.conf`, `/etc/gai.conf`, `/etc/resolv.conf`, `/etc/services` and `/etc/protocols` exists in the sandbox. `getaddrinfo("localhost")` (with and without `AI_ADDRCONFIG`), `gethostbyname("localhost")` and the C library's `getaddrinfo` all returned `EAI_AGAIN` (-3) in 0 to 3 ms; so did a name that is only in the host's `/etc/hosts` and `example.invalid`; a numeric `127.0.0.1` worked. So `EAI_AGAIN` is not a timeout: with no `nsswitch.conf` glibc uses `hosts: dns [!UNAVAIL=return] files`, the `dns` source has no resolver and no network and reports a temporary failure at once, and the `files` source has no file to read. Raw `bwrap` probes (a bare profile with `--ro-bind-data`): a hosts file alone makes `localhost` resolve (this glibc falls to `files` when `dns` has no resolver) and leaves an external name at `EAI_AGAIN`; an `nsswitch.conf` alone leaves `localhost` at `EAI_NONAME` (-2) for a family-less `getaddrinfo` (`EAI_NODATA` (-5) appears only with `AF_INET` or with `gethostbyname`); both together give `localhost` and `EAI_NONAME` (-2) for an external name. The `nsswitch.conf` is kept so the answer does not depend on the C library's built-in default (a different default, or a `dns` source with a configured resolver, behaves differently) and so no DNS module is loaded.

| Check inside the sandbox, with the fix | Result |
|---|---|
| `/etc/hosts`, `/etc/nsswitch.conf`, `/etc/host.conf` | the exact synthetic text (compared with literal strings in the test, not the code's constants), mode 0444, opening for append fails (`EROFS`/`EACCES`); `host.conf` is the single line `multi on` |
| `/etc/resolv.conf`, `gai.conf`, `hostname`, `services` | absent |
| `getaddrinfo("localhost")` | `127.0.0.1` and `::1` (the synthetic `host.conf` has `multi on`; without it a lookup without a family stops at the first line and returns only `127.0.0.1`); `AF_INET` gives `127.0.0.1`, `AF_INET6` gives `::1`, `ip6-localhost` gives `::1`; the same with `AI_ADDRCONFIG`; `gethostbyname` gives `127.0.0.1`; the C library gives 0 |
| a loopback TCP client and server, the client connecting to the name `localhost`; binding `("localhost", 0)` | works, echoes; binds `127.0.0.1` |
| a TCP server bound only to `::1`, the client connecting with `socket.create_connection(("localhost", port))` | works (both families are tried); the IPv4-only server in the row above still works |
| `gethostname()` | the host's name, as before |
| the host's own name and every other name on the host's `/etc/hosts` lines | `EAI_NONAME`, not resolved; none appears in the file the sandbox reads |
| `getaddrinfo("example.com")` (plain, with `AI_ADDRCONFIG`), `gethostbyname`, the C library | `EAI_NONAME` (-2) in under 1 ms each (the test bound is 1 s): no timeout loop |

The whole real-bubblewrap suite (`make live-bwrap`) on the final tree: 108 passed, 3 skipped, 111 selected (the same three as before: the heavy 2.4 GB test, the core-pattern test, the pytest-of-a-small-project test). The filter-less control of the nested-namespace test now passes the descriptors of the plan to `bwrap` (the synthetic files are bound by descriptor). The seccomp filter is unchanged. The unit tests (`tests/test_sandbox.py`, the last block) pin the argv, the content, that no host `/etc` file for names is bound and that the descriptors are closed.

## Install phase and filtered proxy (issue #47, D-55)

Run 2026-12-05 on the same host (bubblewrap 0.13.1, Linux 5.15.0-179, x86_64; the sandbox's `python3` is 3.10.12). `tests/live/test_install.py` (26 tests, about 14 s) runs `installrun.run_install` against the real `bwrap`, the real seccomp filter and the real proxy; the "registry" is a TCP server on `127.0.0.1` in the test process. **No real network is used and none is needed**: the production policy refuses loopback, so the tests that need a successful tunnel give the proxy `UnsafeTestHooks` (one allowed name resolves to the local server, the address check is off, the port 443 is mapped to the server's port); every refusal test either leaves the hooks out or leaves the production address check on, and each asserts that the registry accepted **no** connection. The install commands are two-line programs of the sandbox's own `python3`.

| Check | Result |
|---|---|
| the install command CONNECTs to the allowed name, sends `ping`, gets `pong` | `200`, the registry saw one connection; `install-run.json` has `network: proxy`, one `allowed` event with 4 bytes each way, no denial |
| a name that is not allowed, a subdomain of an allowed name, port 80, `127.0.0.1`, `169.254.169.254`, `[::1]`, `10.0.0.1`, `192.168.0.1`, `2130706433`, `0x7f.0.0.1`, `localhost`, `user@pypi.org` | each answered with a status other than `200`; the registry accepted 0 connections; one denial recorded, no `allowed` event |
| the allowed name resolves (fake resolver) to `169.254.169.254`, `127.0.0.1`, `10.1.2.3` or `::1`, production address check | refused with reason `address_refused` each time; 0 connections to the registry |
| from the install command: connect to the registry's loopback port directly, to a public address, to the metadata address, resolve `pypi.org`, send a UDP datagram | all fail, with the errnos the test asserts: `ECONNREFUSED` (111) for the registry's loopback port, which is the sandbox's own `lo` (a different namespace than the host's), `ENETUNREACH` (101) for the public and the metadata address; no resolution; the UDP send fails |
| no hosts configured | no proxy variables, no `/rr`, nothing listening on 3128, no proxy directory left; `network: none` |
| the command's own sandbox call after an install | the install's file is there; no proxy variable, no `/rr`, no listener on 3128, no network |
| after the phase | the proxy directory and socket are gone, no process whose command line holds the test's marker or `forward.py` is left (a `setsid` child started by the install included) |
| an install that sleeps past `install_timeout: 1s` with a `setsid` child | `failed`, `timed_out`, ended well inside the test's 30 s bound, the child gone |
| output of 2 MB with `install_max_output_bytes: 4096` | `truncated`, at most 4096 bytes stored |
| `install_max_download_bytes: 65536` against a 1 MiB payload | the client received at most the budget plus the `200` line; `limit_hit: download` |
| the install opens a tunnel first (`pong`), finds the forwarder by its command line and kills it | before: the tunnel worked and the registry saw one connection; at least one forwarder was killed; afterwards `127.0.0.1:3128` refuses: the install is cut off, nothing else changes |
| the install connects to `/rr/proxy.sock` itself and asks for `127.0.0.1:443` | `403`, judged like any other client; `unlink` of the socket fails |
| no `python3` on the host (patched) | the code run is skipped, `sandbox_unavailable` |

The whole real-bubblewrap suite (`make live-bwrap`) on the final tree: 134 passed, 3 skipped (the same three as before: the heavy 2.4 GB test, the core-pattern test, the pytest-of-a-small-project test), 0 failed, 137 selected, about 55 s. No model, $0, no real network. **Not verified**: a real registry (`pip` or `npm` through the proxy against the internet), a TLS handshake through the tunnel (the tunnel is opaque bytes; the tests send a two-byte `ping`), other hosts' resolvers, IPv6-only networks, and any host other than this Linux 5.15 machine.

## Round trip (issue #25)

`tests/live/test_roundtrip.py` runs `review-run` as a child process against the real forgectl, pr-comment, agent-spawn, claude-session, wtctl and Claude Code, with `--model haiku`, on one throwaway pull request. It is billed (about $0.007 per review, about $0.03 for the whole file; the printed total adds the `total_cost_usd` of every private result file it could read, so it is a lower bound if some run left none) and never runs in CI or in `pytest` without `-m live`. `make live` runs it too whenever `REVIEW_RUN_LIVE_PR` is set (it is a `live` test); `make live-bwrap` runs only the bubblewrap files and never this one.

```text
export REVIEW_RUN_LIVE_PR=https://github.com/<owner>/review-run-live-fixture/pull/1
make live-roundtrip LIVE_ENV=<file that puts the siblings, claude and brew tools on PATH>
```

`make live-roundtrip` runs pytest with `-s` so the init tools list that the tool inventory test prints is shown.

Every test skips, naming the reason, when `REVIEW_RUN_LIVE_PR` is unset, a sibling or `claude` is not on `PATH`, the gh host file or Claude Code's login file is missing, the login's OAuth access token (`claudeAiOauth.expiresAt`; an absent field does not skip) is expired or expires within 30 minutes, or the bundled `plugin/` tree is group-writable (a checkout at umask 002 needs `chmod -R g-w,o-w plugin`).

**Fixture.** A private repository `review-run-live-fixture` (README: throwaway, never public, never merged) with a tiny Python module and one open pull request (`add-median`) whose `median` has an even-length bug on line 16. Setup: create the private repository `<owner>/review-run-live-fixture` with a `mathutil.py` whose `median` has the even-length bug on line 16 on branch `add-median`, and open it as pull request 1; the pull request URL is the value of `REVIEW_RUN_LIVE_PR` (`https://github.com/<owner>/review-run-live-fixture/pull/1`).

**Isolation.** Each run gets a private `HOME` and `XDG_*` tree under pytest's temp dir. Two credentials are copied into it and deleted at the end of the suite: the gh `hosts.yml` (`REVIEW_RUN_LIVE_GH_CONFIG_DIR`, default `~/.config/gh`, so forgectl can read the fixture; `hosts.yml` is copied whole, so point the variable at a config holding only the fixture account) and Claude Code's login file (`REVIEW_RUN_LIVE_CLAUDE_LOGIN`, default `~/.claude/.credentials.json`; claude-session runs Claude Code under the private `HOME`, so without it the session ends `api_error`). The real review-run state, config and audit are never read or written; the tests post nothing to any pull request. Children are recorded by PID; the only signal sent goes to a recorded PID whose command line is confirmed first. At the end of the suite (or when building the tree fails) leftover `review-run` children and running agents of the private state are stopped by exact PID or id, the credential files are unlinked first, and the tree is removed and checked gone. A SIGKILL or SIGTERM of pytest bypasses these finalizers and leaves the credential copies under pytest's temp dir: delete them by hand. The tmux files leave more behind after a SIGKILL of pytest: a private tmux server (socket `-L rrlive-*`, or `-L default` under a `TMUX_TMPDIR` in the temp directory) with its panes, the `claude` sessions in them and the credential copy. End the server with `tmux -S <that socket> kill-server` and delete the credential copy by hand. Claude Code may refresh the copied token under the private `HOME`, which could rotate the refresh token and invalidate the real login, which is why a token near expiry skips the suite.

### Results

Run 2026-12-01 after issue #121 (the profile also denies `Artifact`, `ClaudeDesign`, `Projects`, `SendUserFile`, `SendUserMessage`, `SendFeedback`, `SetGoal`, `OfferChromeSetup` and `ReadNotifications` by bare name): Claude Code 2.1.333, Python 3.13, model `claude-haiku-5-5`. All 13 tests pass, spend $0.0280. The init tools line: `init tools of this Claude Code: ['Bash', 'Edit', 'Read', 'Skill', 'ToolSearch', 'Write']; unexpected: []`, so the strict inventory test still passes and the denied names were not listed (none of them was listed before either on this account, so the run shows the added denies are accepted and harmless, not that they removed a listed tool). Name check, manual read-only inspection of the 2.1.333 binary without a model call: the tool-name list of the binary holds the nine denied names; `ContinueInProjects` is an internal registry symbol, not a tool name. The two further names `SendToProject` and `SendToProjectContext` (its runtime tools) were added to the profile after this run, on binary inspection only; they were not observed live.

Run 2026-11-30 after issue #119 (the profile denies `NotebookEdit`; tool inventory rule of interface.md): Claude Code 2.1.333, forgectl 0.56.2, pr-comment 0.39.1, agent-spawn 0.38.3, claude-session 0.45.4, wtctl 1.2.2, Python 3.13, model `claude-haiku-5-5`. 12 tests pass and 1 fails (no re-run was made); spend $0.0254 as printed (the failed test's run has no entry, so a lower bound). The failure is `test_bundled_profile_as_configured_profile_leaves_write_working`: `review-run` exited 22 (`artifact_invalid`, pointer `/meta/coverage`, kind `meta_missing`) because the model's `review.json` lacked `meta.coverage`. It passed in the earlier same-day run with the same profile bytes (the bundled profile, identical to the before-change bundled profile plus `NotebookEdit`), so it is a model-output omission unrelated to the tool list. The tests ran the real `pr-comment` 0.39.1 against the schemas pinned at 0.39.0; the pinned artifacts were not changed. The first run of the same day, before #119, had 13 passing and 1 expected failure (the strict pinned-set test); Correction 1 records what it found. The init tools line of this run (printed with `-s`, which `make live-roundtrip` now passes): `init tools of this Claude Code: ['Bash', 'Edit', 'Read', 'Skill', 'ToolSearch', 'Write']; unexpected: []`. `NotebookEdit` was absent (the deny works); `McpTaskCheck` was absent on this run though it appeared in the earlier pre-#119 run of the same day, whose list was `Bash Edit McpTaskCheck NotebookEdit Read Skill ToolSearch Write` (it is account- or flag-dependent; the rule tolerates its presence or absence); `Glob`, `Grep` and `TodoWrite` were absent.

| Test | Expected | Actual | Result |
|---|---|---|---|
| round trip | `done`, schema-valid `review.json`, real `draft check` exit 0 | `done` in about 30 s, one finding on line 16 right side, coverage `full` | pass |
| init tools match the tool inventory rule | every name in the pinned set or an observed extra (`McpTaskCheck`), required tools present, no denied tool (`NotebookEdit` included), `tools_unexpected` 0 and no warning | passes: list `Bash Edit Read Skill ToolSearch Write` (`McpTaskCheck` was present only in the pre-#119 run), no `NotebookEdit` in the list, `tools_unexpected` 0 (before #119 the list held `NotebookEdit` and `McpTaskCheck` and lacked `Glob`, `Grep`, `TodoWrite`: `tools_unexpected` 1 or 2) | pass (no xfail) |
| init skills and posture | `review-run:review-pr` listed | listed exactly; `permissionMode` `dontAsk`; no MCP servers | pass |
| model output discipline | exact path, line and side, honest coverage | line 16, `right`, `full` with `f0001` reviewed | pass |
| frozen artifact | regular file, one link | one link, size matches | pass |
| `draft check` shapes | see Corrections | see Corrections | pass |
| dry run, real siblings | exit 0, `--setting-sources ""`, `--env-allowlist-only PATH` in the dry-run argv | exit 0, schema-valid, all four tool versions parsed | pass |
| missing skill | exit 22 `skill_missing` | an empty `SKILL.md` is absent from the init `skills` (while `review-run:review-pr` is listed): exit 22, no artifact | pass |
| bundled profile as configured profile (`test_bundled_profile_as_configured_profile_leaves_write_working`) | the bundled profile (denying `NotebookEdit`) as a configured profile: tool absent from the init list, Write still works | passed in the earlier same-day run (list lacks `NotebookEdit`, `artifacts/review.json` written, run `done`); in this run exit 22 `artifact_invalid` (`/meta/coverage`, `meta_missing`): the model omitted `meta.coverage`; no re-run | fail |
| `run --no-wait`, then `wait` | `run: null` launch, `wait` finalizes | `running`/`session` with an agent id; `wait` ends `done`, teardown `done` | pass |
| `cancel` of a live session | stop, teardown, 143 | `canceled`, 143, teardown `done`, no agent left | pass |
| SIGTERM to a blocking `run` | `canceled`, 143, nothing left | `canceled`, 143, no agent left | pass |
| plain `pytest` | collects nothing of this file | all deselected | pass |

### Missing `meta.coverage` (issue #123)

Measured 2026-12-01 with Claude Code 2.1.333, model `claude-haiku-5-5`, the fixture pull request, a private `HOME` per measurement, runs alternating between the default profile (odd runs) and the bundled profile as the configured profile (even runs, the configuration of the run that failed in #119). Per run: the end state, reason, exit code, the `{pointer, kind}` errors of a failure and `total_cost_usd`.

| Measurement | Runs | `done` | `artifact_invalid` (missing `meta.coverage`) | Other failure | Cost |
|---|---|---|---|---|---|
| Before (wording of #119) | 15 | 14 | 0 | 1 (`unreported`, exit 14) | $0.1472 |
| After (this change) | 15 | 15 | 0 | 0 | $0.1260 |

Three smoke runs before the first measurement (all `done`, $0.0251 in all) are not in the table. Every one of the 30 stored `review.json` files carried `meta.coverage` (`{"reviewed": ["f0001"]}`). The failure of #119 did not reproduce: the observed rate of the missing field is 0 of 33 runs here, while the #119 run had one failing review in a single sample (not comparable as a rate), so the true rate is low (a 95% upper bound of about 10% from 30 runs) and the table does not show an improvement from the wording, only that the rate after is not above the rate before. Total spend of the task: $0.2983.

Findings.

- **Cause of the original failure** (not reproducible, so a diagnosis from the contract rather than from a failing artifact): the model omitted a field it was only told about in passing. The header named it as the last item of a long sentence in a dotted form (`coverage.reviewed`), the skill as the end of a bullet, and no example showed the nesting.
- **`draft check` cannot catch it.** `pr-comment draft check` accepts any `meta` object and never looks inside it (a `meta` that is not an object is rejected), so a `review.json` without `meta.coverage` passes it; only review-run's own claim check (`artifact.extract_claims`, kind `meta_missing`) sees the field. The skill also never tells the agent to run the check, and the bundled profile leaves `pr-comment` allowed. A check that covers `meta` would have to live in review-run or in a new pr-comment option; this change adds neither.
- **The one other failure** (run 15 of "before", an odd run, so the default profile; `failed`/`unreported`, exit 14) is unrelated: the model ran a compound `ls ...; which claude-session` command that the profile's Bash rules did not allow, was denied ("don't ask" mode), concluded that Bash was denied for the session, wrote `review.json` (with `meta.coverage`) and `summary.md` and then did not run `claude-session report`. Rate 1 of 33 here. The skill could tell the agent that a denied command is per command and that `claude-session report` is allowed; that is a separate issue.

Change: the header now states that `meta.coverage` is required, that it is an object with one key `reviewed` (an empty list when nothing was reviewed), that the review is lost without it, and shows one literal JSON example of the whole `review.json` with all five `meta` keys; both texts tell the agent to read `review.json` back before reporting. `tests/test_plugin.py` parses the example out of the rendered header and runs it through `artifact.extract_claims`, so the example cannot drift from the contract. The schema is not relaxed and review-run does not default the field.

Recommendation: no run of 30 failed, but the 95% upper bound (about 10%) does not exclude 5%, so no retry is added on this evidence; the option is recorded here. If a later live run shows the field missing again, add one bounded repair turn: on `artifact_invalid` with only `meta_missing` or `type` errors, send the session a continuation prompt naming the pointers (closed codes only, never values) and re-check once; the run still ends `artifact_invalid` when the second artifact is invalid.

### More samples of the missing `meta.coverage` (issue #123, 2026-12-08)

The question left open above was whether the rate is low enough to leave alone. 30 more runs of the default skill (`review-run:review-pr`) on the same fixture pull request, with `review-run run --json --model haiku` against the real siblings and Claude Code 2.1.339, bundled plugin 1.0.0 (the skill and header wording of the "After" row, unchanged), the default profile, one private `HOME` and state root for the batch, nothing posted. The driver was a throwaway script over `tests/live/rt_harness.py` (one run, then the other 29 as a batch; it is not committed). Per run: end state, reason, exit code, `summary.coverage_status` and `total_cost_usd`.

| Measurement | Runs | `done` | `artifact_invalid` (missing `meta.coverage`) | Other failure | Cost |
|---|---|---|---|---|---|
| 2026-12-08, plugin 1.0.0 | 30 | 30 | 0 | 0 | $0.2457 |

All 30 ended `done`, reason `null`, exit 0, with `coverage_status` `full` (33 to 55 s per run, $0.0078 to $0.0102 per run). No run needed a retry and none left an artifact with a missing field.

What this shows, and no more. Pooled with the 0 of 130 runs of the current wording counted in the issue (115 evaluation runs and the 15 "after" runs above, all haiku on Claude Code 2.1.333 and 2.1.334; the 7 development runs are not counted) the count is 0 of 160 runs, so the 95 percent upper bound of the true rate is about 1.9 percent (rule of three), below the 5 percent of the third acceptance criterion. The failure of #119 was one run in one sample and has not been seen again in 160 runs of the wording that followed; the cause stays a model-output omission that the present wording makes rare, and the fixture is one small pull request. Not covered: other models, other Claude Code versions than the three listed, large inputs (the 15 paging runs of the evaluation are the only ones). The pooled rate is not above 5 percent, so no follow-up issue with a repair turn is opened; the option recorded above stays recorded (one bounded repair turn on `artifact_invalid` with only `meta_missing` or `type` errors) in case the field is missing again.

### Denied command and `claude-session report` (issue #125)

Measured 2026-12-01 with Claude Code 2.1.333, model `claude-haiku-5-5`, the fixture pull request, a private `HOME` for the whole batch, the default profile, 15 sequential `review-run run --json` runs with the new wording. Nothing was posted to any pull request.

| Runs | `done` | `failed` (`unreported`) | Other end state | Cost |
|---|---|---|---|---|
| 15 | 15 | 0 | 0 | $0.1095 (per run $0.0067 to $0.0083) |

Every run ended `done`, reason `null`, exit code 0, with no errors. Spend of the whole task is the $0.1095 above.

Change: the header and the skill now say in one sentence that a denied command is denied for that command only, not for all of Bash for the session, that `claude-session report`, run as a bare command with absolute paths, is always allowed and must be the last command, and that the run is lost without it. `tests/test_plugin.py` pins the exact sentence in the header (nits on and off) and in the skill, and the golden header files were regenerated on purpose. No schema, profile or allow rule changed.

What this does not show. The failure of #125 was 1 run in 33 (about 3%). With 15 runs the chance of seeing no failure is about 63% at that rate (0.97 to the 15th power), so 15 clean runs are what one expects with or without the wording, and the 95% upper bound on the failure rate from 15 runs is about 18%. The sample cannot show an effect and no fix is claimed. It also did not check whether any of the 15 runs hit a denied command at all: the trigger (a compound `ls ...; which claude-session` command) is a model choice that was not forced, so the wording was possibly never exercised. The 15 live runs measured the sentence without the clause "run as a bare command with absolute paths", which was added in review afterwards because the allow rule matches only the bare `claude-session report` command; no new live run was made for the clause. The only claim is that the wording is in place, pinned by tests, and that 15 live runs ended `done`.

### Further deny probes (issue #127)

Measured 2026-12-01 with Claude Code 2.1.334 (the binary inspected for names is the same), model `claude-haiku-5-5`, `claude -p --setting-sources "" --permission-mode dontAsk --settings <file>` under a private `HOME` and `XDG_*` tree holding a copy of the login (deleted afterwards), a settings file holding only the deny list under test and, where noted, a local stub MCP server (one tool, one resource, no network; `--mcp-config`). Observed through the init `tools` list of the stream-json output. Nothing was posted to any pull request. About 30 one-line runs, under $0.10 in all; one run of the three kept tests spent about $0.012 (`tests/live/test_roundtrip_deny_probe.py`, run with `make live`, or `pytest -m live tests/live/test_roundtrip_deny_probe.py -s`; it needs only a Claude Code login, no fixture pull request).

| Question | Observation | Result |
|---|---|---|
| Does a wildcard deny match a non-MCP tool name? | `Send*` removed `SendMessage` from the init list in 3 of 3 runs (it stayed with no deny and with `mcp__*`); `Notebook*` removed `NotebookEdit`; `ReadMcp*` and `ListMcp*` removed the resource tools. A prefix wildcard on a bare name works. | yes, observed |
| Does `mcp__*` also remove `ListMcpResourcesTool`, `ReadMcpResourceTool`, `ReadMcpResourceDirTool`? | With a connected stub server, `mcp__*` removed `mcp__probe__echo` and left all three in the list (2 of 2 runs; with claude.ai connectors connected in an earlier run they were listed too, `mcp__*` run included). With no server connected none of them is listed. A bare-name deny of the three removed them (2 of 2). | no: they need their own deny |
| Do `RefreshMcpTools` and `WaitForMcpServers` appear? | Not in any init list, with or without a connected stub server. | unobservable here; the denies rest on the binary's names |
| Are the other new names (`SendFile`, `ReadCloudSession`, `FetchInboxMessage`, `ListConnectors`, `SearchMcpRegistry`, `SuggestConnectors`, `AppifactRepl`, `memory_*`, `self_hosted_runner_*`) listed on this account? | None appeared in any init list. | unobservable here |
| Is a denied deferred tool hidden from `ToolSearch`? | A run asked to call `ToolSearch` with `select:CronCreate,SendMessage,EnterWorktree`: with no deny it returned all three tool references (2 of 2); with `CronCreate` and `Send*` denied it returned only `EnterWorktree` (2 of 2). Not tried: a keyword query, and a denied tool called by name (the tool is absent from the list, so the model has nothing to call). | yes for `select:`, observed |
| Does a bare-name deny of a name absent from the session drop the settings file? | After the change, the real round trip under the bundled profile (with 24 new names, most absent here) ends `done`, the init list is `Bash Edit Read Skill ToolSearch Write`, `tools_unexpected` 0, and the bundled profile used as a configured profile still hides `NotebookEdit` with Write working (the round-trip suite's three tests run for this check, $0.0169 as printed; the $0.012 above is the deny-probe tests alone, from a separate single run). The 8 names added in the first review round (`memory_search`, `memory_str_replace`, `memory_append`, `memory_delete`, `PowerShell`, `McpTaskCheck`, `McpTaskResumePolling`, `McpTaskShowQuestion`) rest on binary names and the accepted-absent-name evidence; they were not run live. | pass |
| `McpTaskCheck` | A bare-name deny removed it (it is not matched by `mcp__*` or by the new list; it is now denied by bare name, together with `McpTaskResumePolling` and `McpTaskShowQuestion`; it stays in `session_check.OBSERVED_EXTRAS` so a list from a custom profile that lacks the deny is not unexpected). | now denied |
| `ReadWidgetContext`, `SuggestPluginInstall`, `SuggestSkills` | Seen in the binary's tool-name table. | observed and not denied: not outward-reaching |

Names were confirmed by a read-only regex search of the binary (quoted tool-name strings), not by running a model. `memory_search`, `memory_str_replace`, `memory_append` and `memory_delete` appear in the same binary table as the three `memory_*` names the issue listed; all four are denied by bare name (added in the first review round).

A SIGKILL of pytest during these probe tests leaves the credential copy under pytest's temp dir, like the round-trip suite (see the Isolation note above); delete it by hand.

`sandbox.allowUnsandboxedCommands` was checked and left out of the profile: see issue #127.

### Corrections found

1. **The init `tools` list was not the pinned set on Claude Code 2.1.333 (fixed by issue #119).** It held `NotebookEdit` and, on this account, `McpTaskCheck` (a deferred, account- or flag-dependent tool that no deny named at the time; #127 now denies it), and lacked `Glob`, `Grep` and `TodoWrite`. Resolution: the profile denies `NotebookEdit` (denying it removes the tool and Write still works); `McpTaskCheck` is a documented observed extra (`session_check.OBSERVED_EXTRAS`) that is not counted; the pinned set stays an upper bound, so a pinned tool that the list lacks is not a difference (the review requires only `Skill`, `Read`, `Write`, `Bash` and `ToolSearch`). Any other name is unexpected. The strict test asserts the rule on every run and prints the list; `make live-roundtrip` passes `-s` so the list is shown. The one recorded list after the change (Claude Code 2.1.333) is `Bash Edit Read Skill ToolSearch Write`, within the rule; the pre-#119 run listed `Bash Edit McpTaskCheck NotebookEdit Read Skill ToolSearch Write` (`McpTaskCheck` is an allowed extra when present).
2. **`pr-comment draft check` differs from the fake in four places** (the fake now matches): a missing path is an ordinary exit 2 document (`draft file cannot be opened`, pointer empty, kind null), not an `invalid_draft` envelope; invalid JSON reads `draft is not valid JSON`; a control character reads `control character or lone surrogate`; only a ```` ```suggestion ```` fence (any case, blanks allowed) has kind `suggestion_fence`, a bare ```` ``` ```` passes.
3. A real `draft check` accepts U+2065 (an unassigned code point; no bidi control was tried); a draft of more than 500 findings (501 tested) is refused at `/findings`; over 64 KiB of body is refused at `/body`; a U+2028 in a title is `must be one line` (kind null).
4. `claude-session status` no longer knows a session after the run's teardown forgot it; the finalizer reads the result file while the session still exists, and the tests read the private result file in place.

### Verified items of issues #31 and #42

Verified live: the init object (`skills` entry `review-run:review-pr`, `tools` list, `Task`/`Agent` absent), a Write to `artifacts/*` under `dontAsk`, the absolute-path `claude-session report done --summary-file --artifact` form, `--setting-sources ""` on `launch` and `--env-allowlist-only PATH` in the dry-run argv, the real dry-run shape and exit code, `run --no-wait` (a `running`/`session` run with an agent id), `wait`, `cancel` with stop and teardown, a SIGTERM to a blocking `run`, the `NotebookEdit` deny (the tool is absent from the init list; Write working under it passed in the earlier run of 2026-11-30 and failed in the later one for an unrelated model-output omission), the draft check envelopes and pointers, the stored artifact as a regular one-link file, the real `result_path` stream-json file with the init object within the first 1 MiB, a forgectl diff and facts for an open PR (`show_facts` for a merged or closed PR is still untested), model compliance on the fixture.

Not exercised by the first round trip (the cases below cover some): a `$CSESSION_DIR` command (the model used absolute paths), the Skill tool call itself (the skill ran as the slash command of the prompt), FIFO or hard-link artifacts, an 8 MiB draft, interactive mode, macOS. See "Headless cases of #31 and #42" for the rest.

## Headless cases of #31 and #42

`tests/live/test_headless_cases.py`, run 2026-12-01 as one sequential `pytest -m live` of the file: 11 passed in 360 s. Claude Code 2.1.334, forgectl 0.56.2, pr-comment 0.39.1, agent-spawn 0.38.3, claude-session 0.45.4, wtctl 1.2.2, bubblewrap 0.13.1, Python 3.13, model `claude-haiku-5-5`, native Ubuntu 22.04 (kernel 5.15). Spend of that run $0.0937 as printed (session result files; the deny probe adds about $0.006, which the printed total leaves out). The per-case costs in the table are from the individual recorded runs (rounded) and may not add up to the printed total. All work on these two issues, including the development runs, cost at least about $0.40 (a lower bound: failed runs and runs without a result line are not counted; under the $3.00 limit). Nothing was posted to any pull request: no comment, no label, no review. The only outward effect is a second pull request in the private throwaway repository (see Fixture); `REVIEW_RUN_LIVE_PR_MANY` names it and the large-PR test skips without it.

**Fixture.** A second pull request in the same private repository, `many-files` (six small modules, `mod_1.py` to `mod_6.py`, no defects), is the large-PR case: `https://github.com/<owner>/review-run-live-fixture/pull/2`, never merged. The credential copy of the suite now also gets a wtctl config (`$XDG_CONFIG_HOME/wtctl/config.yaml` holding `hosts.github.com.token_command: [gh, auth, token, --hostname, "{host}"]`): wtctl never uses git credential helpers, so without it the throwaway checkout of a private repository ends `auth_required` and the code run is `skipped` with `throwaway_failed` (observed before the config was added).

| Case | Expected | Observed | Cost | Result |
|---|---|---|---|---|
| needs-input, then `resume` with a new artifact (#31) | first run exit 13 `escalated`/`needs_input`, no artifact; `resume --prompt-file` ends `done`, answer carried, artifact attached again | exit 13, one `post-escalate` delivery (schema-valid, no `post-run`); `resume` exit 0 `done`, the answer's codeword is the first word of the stored review body, `skill_checked`, the session has two result files, one `post-run` delivery (schema-valid, `tools_checked` true, `session_sandbox` `required`), no agent left. The guideline that made the model escalate is a trusted prompt line (`guidelines_file`) | $0.0198 | pass |
| `post-run` payload carries the session posture and warning codes (#31) | `session_sandbox`, `tools_checked`, `tools_unexpected`, `warnings` | present and schema-valid in the payload above | in the row above | pass |
| `--previous <run>` with a real stored `review.json` | accepted, run `done`, `previous_run` set | `done`, `previous_run` equals the id | $0.0079 | pass |
| `--no-implicit-done` recovery (#2) | a session that ends without a report exits 14, agent-spawn makes its one report-resume | a configured profile denying `Bash(claude-session:*)` makes the report impossible, on the assumption that this deny beats the allow claude-session injects for its own report command (observed on Claude Code 2.1.334 in this run only, one observation; nothing pins the precedence, and the test fails loudly if it changes): two result files, `failed`/`unreported`, exit 14, one `post-run`, teardown `done`, no agent left. `--no-implicit-done` is accepted by the installed agent-spawn 0.38.3 and claude-session 0.45.4 on launch and resume. Recovery to `done` was seen once in a development run that only asked the model by guideline not to report; later runs of that wording, and a skill telling it not to, were ignored by the model in 5 of 5 runs, so this pass does not show a successful recovery by the model. Both facts hold: that model-only recovery was not reproduced here, and a second pass later the same day reproduced the recovery mechanism with a plugin skill that defers the report (see "Recovery to `done`: the mechanism"). That second result proves the mechanism only, not that the bundled skill ever ends without a report | $0.031 | pass: report-resume attempted, not a recovery by the model (the mechanism is shown in the second pass) |
| a second plugin's skill through `plugin_dirs` | both skills in the init `skills`, `skill_checked` true | `live-second:second-review` and `review-run:review-pr` listed, run `done`, no `skill_unchecked` | $0.0066 | pass |
| skipped files: no file fits | `too_large`, `no_file_fits`, no agent | exit 12 `failed`/`too_large`, `lower_code` `no_file_fits`, `agent_id` null (real forgectl diff and files) | $0 | pass |
| large PR, partial coverage | files over `limits.max_files` skipped, honest coverage | six files, `max_files: 3`: coverage `partial`; the `skipped` entries with reason `file_cap` are exactly `f0004`, `f0005`, `f0006` (the `file` field holds the manifest ids, assigned in manifest order, so this is deterministic) and `reviewed` is a subset of `f0001` to `f0003` (which of them the model claims is the model's; the others are `not_reviewed` skips) | $0.0068 | pass |
| PR comments input, `--pr-comments required` | real comments listing read | `done`, no `comments_unavailable`/`comments_incomplete` (the fixture pull request has no comments, so only an empty listing was read) | $0.0072 | pass |
| code run end to end (real wtctl, real bubblewrap) | throwaway checkout, sandboxed command, output to the session | `/usr/bin/python3 -c 'import mathutil; ...'` under `sandbox: required`: `code_run` `ok`, exit 0, 2 bytes, 200 ms, `post-run` `code_run_status` `ok`, `wtctl list --throwaways` empty afterwards | $0.008 | pass |
| SIGKILL of the runner mid-session (#31) | never terminal with a live agent; one finalization | the run is `running` after the kill (`show --no-refresh`); after `reconcile` a terminal run has no agent left (never terminal with a live agent); a `running` run is required to be in the same phase only when an agent was live at both `agent-spawn list` calls around the `show` (the session may end between them), otherwise nothing more is asserted; `wait` ends `done` once, teardown `done`, one `post-run` delivery, no agent left | $0.0075 | pass |
| SIGKILL of the runner at the launch moment | recovered, no live agent left | the run was caught with `agent_id` null in phase `session`; `wait` ended it `done` (no warnings); no launching or live agent left. Whether the agent already existed at the kill is not observed | $0.0076 | pass |
| `Workflow`, `ScheduleWakeup`, `Cron*`, `RemoteTrigger`, `Agent` with `Agent` denied | not reachable | control run (no deny): `ToolSearch select:` returned all eight names (including `EnterWorktree`); with the bundled profile as settings: none returned, none in the init list (the profile denies all eight by bare name). Launching an agent through these tools was not exercised | $0.006 | pass |
| Ubuntu AppArmor effect on unprivileged bubblewrap | `sandbox_unavailable` | unobservable: Ubuntu 22.04 on kernel 5.15 has no `apparmor_restrict_unprivileged_userns` sysctl, bubblewrap works (the code run above) | $0 | not applicable on this host |

What the SIGKILL cases do not cover: the issue asks for a kill at each phase, each step of `cancel` and `resume` and each finalize step, which needs injection points a real process does not offer; the two cases here are the live part. The fake-based tests of the rest of #31 are `tests/test_crash_run.py` (the runner killed in front of each sibling call, after the launcher started the agent but before the runner stored it, at the launch moment inside and outside the 120 s window, and in the `code_run` phase: before `wtctl create`, after it and during the sandboxed command), `tests/test_crash_finalize.py` (a crash at each finalize step, with one and with two hook entries, the order of the delivery and the teardown, and the live-agent guard), `tests/test_crash_cancel.py` and `tests/test_crash_resume.py` (each step of `cancel` and `resume`, and each command after the other's interruption), `tests/test_crash_hooks.py` (duplicate delivery, the payload, the child's environment) and `tests/test_crash_lease.py` (a lease that is not renewed, a stale holder, a lost lease, the keeper, with an injected clock). Their crashes are exceptions raised in process at the chosen point, not a signal; the real `SIGKILL` is the two cases above. What an in-process crash cannot represent is either injected by hand after the crash or left to the live cases and this list. Injected: the cleanup a real kill skips, that is the leases the `finally` blocks released (put back as held by an identity that is gone: the run's, the event's and `reconcile`'s), the runner's PID, the prompt files and inputs of the run directory (`prompt.md`, `inputs/`, the resume answer), and the throwaway that `coderun` removes in its `except BaseException` (its record, directory and `throwaway_id` are put back, and `reconcile` must remove it or record `throwaway_leaked`), and the closing record of the audit pair that `cancel_run` writes in its `except BaseException` (removed again, so the pair stays open as after a kill). Not covered: a stray `.<name>.<pid>.<hex>.tmp` file of `copy_artifact` or `write_private_file` (`finalize.py` unlinks it while unwinding) is not reproduced, nor is a hook process group that outlives its parent; a hook child runs under the interpreter in these tests (the `/bin/sh -c` command string is mapped to it), so shell quoting, `$VAR` expansion and pipes in a hook command are exercised by the gateway tests only; the hook child's environment (`REVIEW_RUN_*`) is asserted, its working directory is not (the router substitutes the fake siblings' directory).

A SIGKILL of pytest during this suite leaves its credential copy (the `gh` `hosts.yml` and the Claude login) in the pytest temp directory `rr-live-hc*`; delete it by hand (see the Isolation note above).

**Not run, and why.** (The second pass of 2026-12-02, below, ran several of these; this list is what remains after it.)

- Fork pull request head: needs a pull request whose head repository differs from its base repository. That takes a fork of the private fixture repository (a second login, or an organization fork, which creates a repository): not done on purpose (no fork is ever made by the suite). `throwaway.create` with a ref that cannot be fetched ends `ref_unavailable` and leaves no record (observed below), which is the local half.
- macOS items (`/proc`-less runner liveness, Seatbelt, crontab prompts, iTerm): need a Mac.
- `cron install`/`uninstall`/`--dry-run` and any `crontab -l`: never run from a probe (the crontab incident of 2026-11-28). They stay untested live unless a fake `crontab` on `PATH` is enforced by an autouse guard, which would no longer be a live test.
- `label add|remove` act on the run's own labels in the state store, not on a pull request label: nothing outward to test; the store-level behavior is unit tested. A post-run hook that talks to a real forge would put a comment or label on a pull request: not done.
- The 120-minute backstop, `agent-spawn stop` timings under load, adoption after a killed launcher at several moments, FIFO, hard-link or swapped-in frozen artifacts against the real finalize, and a hostile `--previous` review: need long, loaded or billed runs; not attempted in the second pass.
- `chattr +i`, bind mounts and another uid inside a run directory (`prune`): need root.
- Latin-1 locale for the TUI: only the `C`, `POSIX` and `C.UTF-8` locales exist on this host.
- A terminal that goes away without a SIGHUP (`nohup`, a closed ssh), bracketed paste, slow-link arrow keys and iTerm or WSL terminals for the TUI.
- The interactive trust-dialog and approval prompts are answered by `send-keys`; an interactive `needs-input`/`blocked` run, `resume` into a new window, `agent-spawn resume --mode interactive` of a headless escalated run, and `--keep-on-exit failed` teardown of an unreported pane: not exercised.
- Ubuntu 24.04 AppArmor, WSL, bubblewrap 0.10.0 and a kernel before 5.14: not available on this host.

## Second pass (2026-12-02): no-model cases, TUI, interactive mode, envelopes, recovery

Claude Code 2.1.334, forgectl 0.56.2, pr-comment 0.39.1, agent-spawn 0.38.3, claude-session 0.45.4, wtctl 1.2.2, termctl 0.25.1 (installed into the live tools directory like the others), tmux 3.5a (Homebrew), bubblewrap 0.13.1, Python 3.13, model `claude-haiku-5-5`, native Ubuntu 22.04 (kernel 5.15). Files: `tests/live/test_nomodel_cases.py`, `test_tui_tmux.py`, `test_envelopes.py`, `test_interactive_tmux.py`, `test_pr_states.py`, `test_recovery_attempts.py` and the helper `tmux_driver.py`. Everything runs on private HOME, XDG and `TMUX_TMPDIR` trees; credential copies are deleted at the end of each file.

**Spend.** Counted from the session result files (A and B one billed run each, C four runs of which three are the test's repeats and one an earlier development run): recovery attempts $0.0847 (A $0.0053, B $0.0082, C four runs $0.0173, $0.0208, $0.0170, $0.0161), closed and merged pull request cases $0.0126, envelope cases (about nine headless sessions, several cancelled or killed before a result line) well under $0.10. Interactive sessions write no `result.json`, so their cost is not counted: three reached the model (two of them in the mid-run close and the full review), each a few cents or less on haiku. Parts: recovery $0.0847 and closed/merged pull requests $0.0126 (counted), envelope cases under about $0.10 (an estimate: several runs were cancelled or killed before a result line) and three interactive sessions at a few cents each (not counted): about $0.25 in all. This is a lower bound: failed runs and runs without a result line are not counted. No spend cap is enforced by the suite except the USD 0.30 stop in `test_recovery_attempts.py`.

### Cases that need no model (`test_nomodel_cases.py`, 13 passed)

| Case | Observed |
|---|---|
| wtctl throwaway lifecycle through the product's own `throwaway.create/find_ours/remove` (items 1, 2, 3, 5, 6, 12, 13 of the PR #94 note) | `path` is `<base_dir>/<id>` with a normalized `base_dir`; a plain 0700 directory of the invoking user whose realpath equals the path; the checkout holds the pinned ref; `list --throwaways` with both labels finds exactly the run's record, another run's label finds none; `remove` works with `--decision-id`; a removed record is not listed by default; a second `remove` is exit 10 (the product counts it as gone) |
| three simultaneous `create --throwaway` calls on one repo (item 10) | all succeed, distinct ids and paths, each run finds only its own, all removed |
| `create` with a ref that does not exist (item 11, local half) | `ref_unavailable`, `orphan_possible: false`, no record listed even with `--all` |
| `wtctl create` killed with SIGKILL (its exact pid) 0.4 s in (items 7 to 9) | a `creating` or `partial` record is left (the test skips when the kill landed before any record); the product's `remove_all_ours` cannot remove a `creating` one (it returns "not gone" and names the id, so the code run records a leak, as designed), a partial one may be removable; wtctl's own `reconcile --yes` settles it and the list is empty afterwards |
| real `pr-comment draft check` at 8 MiB, 16 MiB minus one, exactly 16 MiB (compact JSON of 64 KiB-body file-level findings) | exit 0, `valid: true`; one byte over: exit 2, one error at pointer `""`: `draft is larger than 16 MiB` (the review-run cap of 8 MiB on the gateway's stdin is below it and unchanged) |
| `body` of 65536 and 65537 characters | valid, then invalid |
| a real second process holding the `reconcile` lease | `review-run reconcile` exits 0 with `already_running: true`; the same while the holder is stopped with SIGSTOP (alive, not renewing: the lease is kept until its TTL); after the holder is killed (PID and start time verifiably gone) the next `reconcile` takes over at once |
| eight simultaneous `reconcile` processes on one state root | all exit 0, at least one pass ran, `PRAGMA integrity_check` is `ok`, the lease row is gone afterwards |

Prune races that need no root (mode-000 directories) are covered by the unit tests, which use the real file system; the root-only ones are in the list above.

### TUI in tmux (`test_tui_tmux.py`, 13 passed)

A private tmux server (`tmux -L <random> -f /dev/null`, `TMUX_TMPDIR` under the test directory, ended by `kill-server` on that socket), the command run as `echo BEFORE; python -m review_run tui ...; echo EXIT=$?`, seeded runs through the store API.

| Case | Observed |
|---|---|
| draw and quit | header `review-run  page 1  3 runs`, column header, one row per run with the `>` marker, footer `j/k move  enter open  n/p page  r refresh  q quit`; `alternate_on` is 1 while open and 0 after `q`; the shell's `BEFORE` line is hidden while open and back after; `EXIT=0` |
| keys | `j`/`k` move the marker; `n`/`p` page (with `--page-size 2`, page 2 holds one run, `p` on page 1 does nothing); `g`/`G`; Enter, Right open the detail (`run detail`, the run id, state, `running`); Esc and `h` go back to the list (they do not quit); `r` refreshes; a lone Esc in the list quits with 0 |
| Alt+key, F5, `z`, `?` | ignored (the Esc of `M-x` followed by `x` is not read as back); the view stays |
| resize with `resize-window` | the label column drops at 40 columns; at 15x2 the line is `terminal too ~` (the message is cut to the width with a `~`); it redraws at 100x30; a resize with the detail open keeps it |
| read-only | with `--refresh 1s` over several refreshes, a detail view and every key: the store snapshot (database, directory entries) is identical and no `-wal`, `-shm`, audit or log file appears |
| Ctrl-C through the controlling tty (`send-keys C-c`) | exit 130, alternate screen left, `BEFORE` visible again |
| SIGTERM to the exact pid | exit 143, terminal restored |
| the pane's session killed (tmux sends SIGHUP) | the process is gone within 10 s (it does not spin); its exit code is not observable once the pane is gone |
| rows whose skill is not plain text (an ESC sequence, a bidi control, wide and combining characters) | the row cannot be read: the view skips it and the footer says `2 unreadable run(s) skipped` (two seeded rows); nothing of it reaches the screen, and the OSC title in it is not applied (`pane_title` unchanged). Labels, PR and repo are grammar-checked ASCII, so wide characters cannot reach the display through valid rows at all |
| locales `C`, `POSIX`, `C.UTF-8` | list and detail draw in each, every line within 100 columns |
| no store | exit 23 with `unavailable` on the screen; no `state.db` is created |

Recorded, not asserted: the effect of `g` and `G` (jump to the top or bottom), that `r` refreshes (the view is only checked to stay up), the exact text of the detail view beyond `run detail`, the run id, state and `running`, and the SIGHUP exit code (not observable once the pane is gone). Asserted: page 2 holds one run, `p` on page 1 does nothing, every row is drawn at 40 columns, `terminal too ~` at 15x2, and two unreadable rows are reported with nothing of them on the screen (checked with `capture-pane -e` for escape sequences).

### Interactive mode in tmux (`test_interactive_tmux.py`, 4 passed)

termctl starts the window in a private tmux server: the test sets `TMUX_TMPDIR` to a fresh 0700 directory and `TERMCTL_SOCKET` to an absolute socket path in it, and refuses to run unless `termctl open --dry-run` names that socket (an unset or unusable `TMUX_TMPDIR` makes termctl fall back to `/tmp/tmux-<uid>/default`, the user's own server; it was seen to do so in a dry run only). The human is played with `send-keys`. On a fresh private HOME Claude Code shows, in order: the theme choice (Enter), a security note (Enter), the folder trust dialog (the default is `No, exit`: Down, Enter) and two `Yes, add it` approval dialogs (Down, Enter); a HOME that has seen them shows only the trust and the two approvals.

**Fragility of the dialog handler.** The handler recognises the screen texts of Claude Code 2.1.334 (`Choose the text style`, `Press Enter to continue`, `Yes, I trust this folder`, the `No, exit` / `Yes, ...` approvals). A different version with other texts is not answered: the tests then skip with "Claude Code dialogs not recognised (version-dependent screen texts)" instead of failing or passing silently (the full-review test also skips when the run ends non-zero with a dialog still on the screen). Before any key is sent the tests read `agent-spawn show --json`: its placement is the mode string (`window`) and carries no socket path, so the check that the window sits on the private server is the `tmux list-windows` listing of the private socket plus termctl's dry run in the fixture.

| Case | Expected (from the #39 note) | Observed | Cost |
|---|---|---|---|
| window closed (`tmux kill-window`) at the trust dialog | `failed`/`killed`, exit 15 | exit 15, state `failed`, reason `killed`, mode `interactive`; agent `torn_down`, `park_reason: killed`, `needs_attention` null, placement `window`; teardown `done`; no agent left | $0 |
| user quits at the trust dialog (`No, exit`) | `failed`/`unreported`, exit 14 | exit 14, `unreported`; agent `park_reason: unreported`; teardown `done` | $0 |
| window closed while the model is thinking | `killed`, exit 15 | exit 15, `killed`; agent `park_reason: killed`; no agent left | a few cents (not counted) |
| a full interactive review | `done`, `skill_unchecked`, `tools_unchecked`; does the window auto-exit? | exit 0 `done` 20 s after the dialogs, warnings `skill_unchecked` and `tools_unchecked`, `agent.park_reason: done`; the window closed by itself (`auto_exit`), none left, no permission prompt was needed (`dontAsk`: a Bash call was denied, the model used Read instead) | a few cents (not counted) |

Recorded, not asserted: the agent fields of the closed-window cases (`status`, `park_reason`, `needs_attention`, `placement`), the teardown values, the warnings of the killed runs, and the time and cost of the full review. Asserted: the exit code, state and reason of each case, no agent left (the first three cases), and for the full review exit 0 `done` with the `skill_unchecked` warning (the tests skip rather than fail when the dialogs are not recognised).

### Real envelopes and states (`test_envelopes.py`, answers to review-watch#37)

| Question | Observed |
|---|---|
| `--version` | `review-run 0.33.6` |
| PR forms | a URL, an upper-case host, an upper-case owner and `host/owner/repo#N` all give the same canonical `pr` (`github.com/<owner>/<repo>#N`) |
| `no_tmux` | `run --mode interactive` with a `PATH` that has no tmux: exit 12, `{"error": {"code": "failed", "reason": "no_tmux", "tool": "termctl", "lower_code": "tmux_missing", "message": ...}}`; nothing allocated (`agent-spawn list` empty). With a private `TMUX_TMPDIR` that termctl refuses (group-writable) the `lower_code` is `server_unavailable` |
| `schema_newer` | with `schema_version` 999 in `state.db`: `list`, `show`, `reconcile` and `run` exit 12 `{"error": {"code": "failed", "reason": "schema_newer", "details": {"found": 999, "known": 3}}}`; `list --read-only` exits 23 `{"code": "unavailable", "reason": "store_newer", "details": {"found": 999, "known": 3}}`. `run --dry-run` exits 0 with `would_exit: 0` (filed as #137) |
| `plugin_changed` | an escalated run of `--skill live-extra:extra-review`; after a byte appended to that plugin's SKILL.md, `resume` exits 12 `{"error": {"code": "failed", "reason": "plugin_changed", "message": "the plugin directories changed since the run was created"}}`, no `tool`, and the run stays `escalated`/`needs_input`. A change to a plugin directory that was not passed (only listed in `plugin_dirs`) is not seen: the hash covers the passed directories |
| `run --no-wait --json` | exit 0, `state: running`, `phase: session`, `exit_code: null`, `agent_id` and `csession_id` set, `anchor` (`base_ref`, `base_sha`, `head_sha`, `merge_base_sha`) set, `head_sha`, labels as given in order with duplicates kept (`["z=1","a=1","a=1"]`) |
| `show` of an escalated run | exit 0 (the run's 13 is `run`'s and `resume`'s exit code, not `show`'s) |
| `show --draft` without a stored draft | exit 10 `not_found`, `details.run_id`, message `the run has no stored draft` (running, escalated and killed runs alike) |
| `cancel` of a live agent (`run --no-wait`) | exit 0, `{action: "stop", changed: true, run: ...}`; the run is `failed`/`canceled`, exit_code 143, teardown `done`, no agent left |
| `cancel` of an escalated run | exit 0, `action: "none"`, `changed: true`; the run is `failed`/`canceled`, 143, teardown `done`, no agent left |
| `cancel` of a run whose runner was SIGKILLed before the agent existed | exit 0, `action: "none"`, `changed: false`: the refresh inside `cancel` had already ended the run `failed`/`runner_lost` (exit_code 12); a second `cancel` exit 0 `changed: false`; an unknown id exit 10 `not_found` (`no such run`) |
| SIGTERM / SIGINT during a blocking `run` once an agent id is stored | exit 143 / 130, one run object on stdout, the run `failed`/`canceled` with `cancel_requested_at` set and exit_code 143 / 130, no agent left |
| SIGHUP during a blocking `run`, once the run is in its session phase with an agent id stored | SIGHUP in the late window (agent id stored): the run stays running, no cancellation, 1 live agent; the later wait ends done. Launcher in flight (observed live): launch.json is the interrupted envelope; recovery gives runner_lost, or done/killed when a session was already started; never launch_failed with a live agent. The live-agent half of #138 (a live agent left behind by an interrupted launcher) was not reproduced live |
| stderr in `--json` mode | the one-line human message (`review-run: failed: ...`) is also printed on stderr next to the JSON envelope on stdout |

Not observed: `retry_after` placement in a retryable `lower_failed` (needs a rate-limited forgectl), the `--help` text beyond its first line, and a rate-limit envelope.

### A pull request closed or merged during the review (`test_pr_states.py`, 2 passed)

Outward effects, all in the private fixture repository: two throwaway branches and pull requests per case through the GitHub API, the merged case merged into a throwaway base branch (asserted `!= main` before the call; `main` is unchanged), the branches deleted afterwards (the closed and merged pull requests #3 and #4 stay as records). Nothing is posted: no review, no comment, no label. Because the file writes, it skips unless the repository named by `REVIEW_RUN_LIVE_PR` is private (`gh api repos/<owner>/<repo> --jq .private`, with the copied gh login) or `REVIEW_RUN_LIVE_ALLOW_WRITES=1` is set. Writes: throwaway branches, pull requests and a squash merge into a throwaway base branch. At the end each branch deletion is checked: a failure or timeout is reported as a warning and an assertion that lists the branches left.

| Case | Observed | Cost |
|---|---|---|
| review launched with `run --no-wait`, the PR closed, then `wait` | `done`, exit 0; `forgectl show` of it is `state: closed` with the same head; `summary.head_moved` false (the end head read is not state-checked, as designed) | $0.0061 |
| the same with the PR merged into a throwaway base | `done`, exit 0; `state: merged`, `merged_head_sha` present, `head_moved` false | $0.0065 |
| a new `run --dry-run` on each | exit 20 `refused`, reason `not_open`, `details.state` `closed` / `merged`, `tool` `forgectl` | $0 |

### Recovery to `done`: the mechanism (#2, `test_recovery_attempts.py`)

`--no-implicit-done` recovery: a session whose first run ends without a report is resumed once by agent-spawn, and that run reports. Three ways were tried, then the one that worked was repeated. The test file starts five billed runs: A once, B once, C three times (`parametrize`); the table's "4 of 4" for C is those three plus one earlier development run of C.

| Attempt | Observed |
|---|---|
| A. `max_turns: 2` | first run stops at the turn limit: exit 16, `failed`/`timeout`, one result file, no resume. By claude-session's outcome table the turn limit is `timeout`, not `exited-unreported`, so this can never reach the report resume |
| B. a guideline saying to end the turn without reporting | the model reported in the first run anyway: `done`, one result file |
| C. a plugin skill that says: write the files, end the turn with `files written`, report only when the supervisor's follow-up message arrives | 4 of 4 runs (the 3 test repeats and the development run): first run issues 0 `claude-session report` commands, agent-spawn's automatic report resume starts a second run (two result files), which issues 1 report; the run ends `done`, exit 0, no warning |

What this proves, and what it does not. It proves the recovery MECHANISM only: with a plugin skill that is itself told to defer the report, the first run ends without one, agent-spawn's automatic report resume starts a second run, that run reports and the run ends `done`. It does not show that the bundled skill ever ends a first run without a report: attempt B showed the bundled skill reporting in its first run, so the end-to-end case of an unreported bundled-skill run recovering stays unobserved. The header's wording still tells the model that the run is lost without a report, so a guideline alone is not enough.

Assertions. Attempt A records its outcome (expected exit 16, `timeout`, one result file) and asserts only the closed exit codes, plus reason `timeout` when the exit is 16. Attempt B is model dependent: only the closed exit codes are asserted and its outcome is a noted observation. Attempt C must not pass when no recovery happens: it asserts two result files, 0 report commands in the first run and at least 1 in the second, and the final state `done` with exit 0; when the model reported in its first run (one result file) it skips with that reason.

### Corrections and findings

- termctl resolves its server from `TMUX_TMPDIR` only when that directory exists and is not group- or world-writable; otherwise it silently uses `/tmp/tmux-<uid>/default`. A live test that opens windows must pin the socket (done above).
- Claude Code on a fresh HOME shows the dialogs listed above even with the login file copied; a HOME seeded from a previous run shows only the trust and approval dialogs.
- A dry run does not report `schema_newer` (#137).
