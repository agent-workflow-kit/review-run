# review-run

Run a review skill on a pull request and store the resulting review draft.

## Status

Implemented in the 0.x series, including the code run. Commands: `run`, `resume`, `wait`, `list`, `show`, `reconcile`, `prune`, `cancel`, `cron`, `export`, `validate`, `label` and `tui`. The real-bubblewrap suite is in `tests/live` ([`docs/live-tests.md`](docs/live-tests.md)). The billed evaluation of the default skill and of paging (issue #43) is `make evals`, run by hand and never in `make verify` or CI; its design, results and limits are in [`docs/evals.md`](docs/evals.md). The interface is declared stable at 1.0 (`docs/interface.md`, Status). The maintainer cut 1.0 with some verification still open: the fork-PR, Ubuntu 24.04 and WSL runs (#42), the macOS checklist run (#44), the aarch64 seccomp check (#150), the quick start on a clean machine, `cost_usd` on the run object (#133) and `meta.coverage` omissions (#123). Each is listed with its status in [`docs/1.0-readiness.md`](docs/1.0-readiness.md); none is claimed as done. The rules are in [`docs/interface.md`](docs/interface.md), the decisions in [`docs/design.md`](docs/design.md) and the staged plan in [`docs/plan.md`](docs/plan.md).

## Layer

L3 (workflow)

## What it does

- Skill-wrapper: runs a review skill (default `review-run:review-pr`; `review-run:review-security` is a bundled, opt-in security-only skill and `review-run:review-deep` a bundled, opt-in multi-pass one) on a PR, headless by default, and blocks until the review is `done`, `escalated` or `failed`.
- Pre-fetches the PR through forgectl and pr-comment into a fenced prompt, a manifest and one patch file per changed file, so the session needs no git-host credentials and never has a checkout (kind `review`, sandbox required, no setting sources, cwd in the session directory).
- Optionally (per repo, in your own config) runs a command on the PR's code first, in a no-network bubblewrap sandbox in a throwaway checkout, and passes its sanitized output to the session as untrusted text.
- Optionally (opt-in, `install_command` in the same repo entry) runs an install step first, offline or with HTTPS to an exact allow list of host names through review-run's own filtered proxy; with allowed hosts it needs a host `python3` (`/usr/bin/python3` or `/bin/python3`) for the forwarder inside the sandbox, and `review-run validate` warns `sandbox_unavailable` when it is missing (docs/interface.md, install phase).
- Validates the review the session reports: lossless normalization, then `pr-comment draft check`. Stores its own immutable copy as a pr-comment review draft whose `meta.review_run` carries the verdict, severity counts, model-reported risk, coverage (full or partial), PR facts and the code-run summary.
- Tears its review agent down once the run is terminal; an `escalated` run keeps its agent until `review-run resume`, `review-run cancel` or the escalation expiry (`escalation_ttl`, 7 days by default) ends it.
- Never posts anything: posting is pr-comment's job and the decision belongs to the caller.

## Commands

```text
review-run run <pr> [--skill S] [--mode headless|interactive] [--label k=v] [--previous <run>] [--pr-comments off|on|required] [--no-wait]
    [--model M] [--timeout D] [--hook NAME=CMD] [--actor A] [--override-escalation] [--dry-run] [--json]
review-run resume <run> --prompt-file F|- [--no-wait] [--hook NAME=CMD] [--actor A] [--json]
review-run wait <run> [--timeout D] [--json]
review-run list [--state S] [--pr P] [--repo ID] [--label k[=v]] [--head SHA] [--since T] [--limit N] [--cursor C] [--read-only] [--json]
review-run show <run> [--no-refresh] [--draft] [--json]
review-run cancel <run> [--actor A] [--dry-run] [--json]
review-run label add|remove <run> <k=v>... [--actor A] [--decision-id ID]... [--dry-run] [--json]
review-run reconcile [--dry-run] [--json]
review-run prune [--older-than D] [--dry-run] [--json]
review-run cron install|uninstall [--dry-run] [--json]
review-run export [--log] [--since T]
review-run validate [--json]
review-run tui [--state S] [--repo ID] [--label k[=v]] [--since T] [--page-size N] [--refresh D]
```

Exit codes: 0 done, 1 internal error, 2 usage error, 10 not found, 11 vetoed, 12 failed outside the session, 13 escalated, 14 to 18 the session's outcome (passed through from agent-spawn), 20 refused, 21 ambiguous, 22 the session finished but its artifact is missing or invalid, 23 `list --read-only` or `tui` found no store to read, 130 and 143 interrupted (130 also when `tui`'s terminal goes away; `tui --refresh` is 0 or 1s to 1d). Everything else is in `docs/interface.md`.

## Dependencies

- `forgectl` (pre-fetch of PR facts, files, diff and CI); binding A.
- `pr-comment` (`draft new` and `draft check`; review-draft schema pinned in tests); binding A.
- `agent-spawn` (launches the headless review session through claude-session); binding A.
- `claude-session` (`status`, for the skill check); binding A.
- `wtctl` (throwaway checkout, only when a repo configures `run_pr_code`); binding A.
- `bwrap` and `socat` on Linux and WSL2 (the code-run sandbox and Claude Code's session sandbox); install with your distribution's package manager (for example `apt install bubblewrap socat`). The code-run sandbox loads a seccomp filter that has tables for x86_64 and aarch64 only (the aarch64 table is not verified on aarch64 hardware); a Linux host of another architecture gets `sandbox_unsupported` (the code run is skipped under `required` and `preferred` alike, never run unsandboxed). On macOS the default `required` skips the code run (`sandbox_unsupported`): `required` means the bubblewrap profile, and the macOS mechanism, a Seatbelt profile run by `/usr/bin/sandbox-exec`, is weaker (no pid, ipc or uts namespace, no seccomp filter, no `RLIMIT_NPROC`, `osascript` runs, the host name is readable, and `sandbox-exec` is deprecated); `preferred` runs the code run under Seatbelt when it works and lowers to unsandboxed with a warning when it does not, and `off` runs it unsandboxed (see issue #156 for the descendant handling and the residual risks in the interface for what Seatbelt does not do). The Seatbelt profile and its process-table protection were observed on a GitHub-hosted macOS runner (run 47486733248, commit `fad2131`, Seatbelt job 30 passed; other processes' environments are not readable, their pids are, and the protection needs the command to run in its own session); the audit word `required` of a Seatbelt run does not mean `bwrap`-strength isolation (the mode to trust is `meta.review_run.code_run.sandbox`). macOS: the model-free paths ran green on a GitHub-hosted macOS runner (a manually started workflow; results and the findings of its first run in [`docs/macos-checklist.md`](docs/macos-checklist.md)); the human checklist on a person's Mac has not been run, and interactive mode is unverified. An unsandboxed code run does not end or report leftover descendants on macOS (issue #156).
- `claude` (Claude Code), used by claude-session.

A missing sibling tool exits 12 (`tool_missing`) and names its install command.

## Install

```sh
uv tool install git+https://github.com/agent-workflow-kit/review-run
```

Quick-start note: review-run refuses a bundled plugin directory that group or others can write to, so a clone or install made under `umask 002` (the default on some distributions) ends every run, and `review-run validate`, with `config_invalid`. The message names the fix. For a clone run in the checkout it is `chmod -R g-w,o-w plugin`; for an installed copy the message prints the path to use. The check is deliberate (the plugin is trusted input) and is not relaxed.

## Quick start

1. Install the sibling tools review-run calls, each the same way as review-run (`uv tool install git+https://github.com/agent-workflow-kit/<tool>` for `forgectl`, `pr-comment`, `agent-spawn` and `claude-session`; `wtctl` too if you will use `run_pr_code`). Until they are on `PATH`, `review-run validate` exits 12 naming the first missing one. Also have `tmux` (agent-spawn needs it), and for the code run `bwrap` and `socat`.
2. `uv tool install` warns when its bin directory is not on `PATH`; run `uv tool update-shell` and open a new shell.
3. Log in to the git host (`gh auth login` for github.com; forgectl calls `gh` and exits `auth_required` without a credential) and to Claude Code (`claude`, then `/login`).
4. `review-run --version`, then `review-run validate`. It reads and changes nothing, calls no model and exits 0 with `ok` when the config loads, the siblings meet their minimum versions and the bundled plugin directory is accepted (see the umask note above).
5. `review-run run --dry-run <pr-url>` prints what a run would do (resolved skill and settings, the launch command, the manifest, the sibling versions) without starting a session or calling a model. It does read the pull request through forgectl.
6. `review-run run <pr-url>` runs the default skill and blocks until `done`, `escalated` or `failed`; add `--model haiku` for a cheap first run. The draft is stored, never posted: `review-run show <run> --draft` prints it and posting is pr-comment's job.

## Documentation

- System architecture: [`../awkit-docs/architecture.md`](../awkit-docs/architecture.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/architecture.md))
- Tool design guide: [`../awkit-docs/design-guide.md`](../awkit-docs/design-guide.md) ([published](https://github.com/agent-workflow-kit/awkit-docs/blob/main/design-guide.md))
- This tool's design: [`docs/design.md`](docs/design.md)
- This tool's interface: [`docs/interface.md`](docs/interface.md)
- This tool's plan: [`docs/plan.md`](docs/plan.md)
- 1.0 readiness (traceability, open gates, cut procedure): [`docs/1.0-readiness.md`](docs/1.0-readiness.md)

## License

MIT — see LICENSE.
