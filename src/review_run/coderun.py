"""Run order step 6, the code run (interface.md, Code run): the throwaway lifecycle (issue #32).

``run_step`` creates the run's throwaway through ``throwaway``, hands it to a ``CodeRunner``, and
removes it on every path out (a returned result, a skip, any exception, a signal), then records
the outcome. Only the lifecycle lives here; what runs in the throwaway is the runner's business:

* The sandbox check and profile (``sandbox``, #33): the ``required`` / ``preferred`` / ``off``
  decision and the skips ``sandbox_unavailable``, ``sandbox_unsupported``, ``ro_bind_refused`` and
  ``throwaway_failed`` (a throwaway path or command the sandbox refuses) are made here before the
  runner is called, which receives the ready ``SandboxPlan`` (argv, environment, descriptors).
  ``sandbox_failed`` (bwrap started but failed before the command ran) belongs to the runner.
* The runner (``codeexec``, #34: argv-only command, environment, limits, process tree) is the
  default; it writes ``code-run.json`` and ``code-run.txt`` for a command that ran (#35, the
  final formats). This step writes ``code-run.json`` for a skip and checks what a runner that ran
  left (``_check_ran``); the runner of the flow writes the ``not_configured`` file
  (``not_configured_doc``) for a repo without ``run_pr_code``.

Nothing inside the throwaway is read, listed, executed or followed here.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from . import sandbox, signals
from .audit import FINALIZER_ACTOR, AuditWriter, Caller, LogWriter
from .errors import ReviewRunError
from .fsmodes import write_private_file
from .meta import CODE_RUN_KEYS, CODE_RUN_NAME, CODE_RUN_OPTIONAL, code_run_of, load_code_run
from .prompt import CodeRunInput
from .store import Lease, Run, Store
from .throwaway import (
    ID_RE,
    LEAK_LIMIT,
    PENDING,
    CreateSkip,
    Throwaway,
    create,
    remove,
    remove_all_ours,
)

if TYPE_CHECKING:  # installrun imports codeexec, which imports this module
    from .installrun import InstallOutcome


@dataclass(frozen=True)
class RunContext:
    """What a runner gets: the verified throwaway (an absolute path it may bind), the run's
    ``run_pr_code`` config and its directory (for the output file, outside the throwaway)."""

    throwaway: Throwaway
    config: Mapping[str, Any]
    run_dir: Path
    run_id: str
    sandbox: sandbox.SandboxPlan | None = None  # the profile; its descriptors close after the call
    host_env: Mapping[str, str] | None = None  # review-run's environment (for the redaction)
    started: Callable[[], None] = lambda: None  # call once, when the command is known to run
    log: Callable[[str, str], None] = lambda code, message: None  # a closed code, a fixed line


class CodeRunner(Protocol):
    def __call__(self, ctx: RunContext) -> CodeRunInput: ...


class InstallRunner(Protocol):
    """The install phase (``installrun.run_install``): a result, or a skip that skips the whole
    code run with its closed reason."""

    def __call__(self, ctx: RunContext) -> InstallOutcome: ...


def skipped_doc(reason: str) -> dict[str, Any]:
    """``code-run.json`` of a skipped step (the ten keys of ``schemas/defs.json`` ``code_run``)."""
    return {
        "status": "skipped",
        "reason": reason,
        "exit_code": None,
        "signal": None,
        "timed_out": False,
        "truncated": False,
        "bytes": None,
        "duration_ms": None,
        "sandbox": None,
        "output_sha256": None,
    }


def not_configured_doc() -> dict[str, Any]:
    """``code-run.json`` of a run whose repo does not configure ``run_pr_code``."""
    return {**skipped_doc("sandbox_unavailable"), "status": "not_configured", "reason": None}


def write_code_run_file(run_dir: Path, doc: Mapping[str, Any]) -> None:
    """Write ``code-run.json`` (0600, atomically): the ten keys of ``schemas/defs.json``
    ``code_run`` plus ``incomplete`` when it applies, sorted, ASCII, one line and an LF. The
    document is validated first (``meta.code_run_of`` holds the schema's rules, so what is
    written is what ``meta.load_code_run`` accepts); a document that breaks them, or carries a
    key the schema does not know, is a bug of this tool: ``internal``, never written."""
    allowed = {*CODE_RUN_KEYS, *CODE_RUN_OPTIONAL}
    if not isinstance(doc, Mapping) or not set(doc) <= allowed:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ReviewRunError("internal", "code-run.json would hold a key the schema does not know")
    checked = code_run_of(dict(doc))
    data = json.dumps(checked, sort_keys=True, ensure_ascii=True).encode("ascii") + b"\n"
    write_private_file(run_dir / CODE_RUN_NAME, data)


def _check_ran(run_dir: Path, result: CodeRunInput) -> None:
    """A runner that ran must have left a ``code-run.json`` that loads and agrees with what it
    returned (the prompt's facts and output are the stored ones): else ``internal``. The stored
    text itself is not read back; its sha256 is compared with the returned output's."""
    doc = load_code_run(run_dir, configured=True)
    text = result.output.encode("utf-8", "surrogatepass")
    same = (
        doc["status"] in ("ok", "failed")
        and doc["exit_code"] == result.exit_code
        and doc["signal"] == result.signal
        and doc["timed_out"] == result.timed_out
        and doc["truncated"] == result.truncated
        and doc["duration_ms"] == result.duration_ms
        and doc.get("incomplete") == result.incomplete
        and doc["output_sha256"] == hashlib.sha256(text).hexdigest()
    )
    if not same:
        raise ReviewRunError("internal", "code-run.json does not match the code run's result")


def argv_sha256(command: object) -> str:
    """The audit hash of the configured argv (never the argv itself)."""
    text = json.dumps(command, ensure_ascii=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass
class StepDeps:
    store: Store
    lease: Lease
    audit: AuditWriter
    log: LogWriter
    caller: Caller
    run_dir: Path
    runner: CodeRunner | None = None  # None: ``codeexec.run_in_throwaway`` (imported when used)
    install_runner: InstallRunner | None = None  # None: ``installrun.run_install`` (D-55)
    probe: Callable[[], sandbox.Probe] | None = None  # None: ``sandbox.probe`` (looked up per call)
    host_env: Mapping[str, str] | None = None  # review-run's environment (None: os.environ)
    sleep: Callable[[float], None] = time.sleep


def _anchor_sha(run: Run) -> str:
    anchor = run.anchor
    sha = anchor.get("head_sha") if isinstance(anchor, dict) else None
    if not isinstance(sha, str):
        raise ReviewRunError("internal", "the run has no anchor head for its code run")
    return sha


def _note(deps: StepDeps, run_id: str, event: str, message: str, **kw: Any) -> None:
    try:
        deps.log.write(event, message, run_id=run_id, **kw)
    except (OSError, ReviewRunError, ValueError):  # a log line never decides a run
        pass


def _leaked(deps: StepDeps, run: Run) -> None:
    """Keep the id recorded (the run warning, one log record): ``reconcile`` retries it."""
    deps.store.add_warning(run.run_id, "throwaway_leaked", lease=deps.lease)
    _note(
        deps,
        run.run_id,
        "throwaway_leaked",
        "a throwaway could not be removed",
        level="warn",
        tool="wtctl",
        code="throwaway_leaked",
    )


def _remove_recorded(
    deps: StepDeps, run: Run, throwaway_id: str, decision_ids: Sequence[str]
) -> bool:
    """Remove the throwaway this run created (ours: wtctl returned it with our labels), in a
    section a signal cannot cut short. The row's value is cleared on success (it is this run's own:
    the id, or the marker when storing the id did not finish); on failure it stays and the run
    carries the ``throwaway_leaked`` warning."""
    actor = deps.caller.actor
    with signals.deferred(raise_on_exit=False):
        gone = remove(throwaway_id, actor, decision_ids, sleep=deps.sleep)
        if gone:
            deps.store.set_throwaway(run.run_id, None, lease=deps.lease)
        else:
            _leaked(deps, run)
    return gone


def _remove_by_label(deps: StepDeps, run: Run, decision_ids: Sequence[str]) -> None:
    """After a create that may have left a record behind (a killed call, nonsense output, a
    signal): remove whatever carries the run's labels. A failure keeps the id (or the marker)."""
    with signals.deferred(raise_on_exit=False):
        gone, left = remove_all_ours(run.run_id, deps.caller.actor, decision_ids, sleep=deps.sleep)
        if gone:
            deps.store.set_throwaway(run.run_id, None, lease=deps.lease)
        else:
            if left is not None:
                deps.store.set_throwaway(run.run_id, left, lease=deps.lease)
            _leaked(deps, run)


def _audit(
    deps: StepDeps,
    run: Run,
    config: Mapping[str, Any],
    throwaway_id: str | None,
    status: str,
    reason: str | None,
    sandbox_mode: str | None = None,
) -> None:
    """The audit ``code_run`` record of an attempted code run (never written for a step that was
    skipped before it tried: ``wtctl_missing`` and ``throwaway_leaks``). ``reason`` is a skip
    reason, or ``canceled`` / ``internal`` for a ``failed`` step ended by a signal or an error."""
    try:
        with signals.deferred(raise_on_exit=False):
            deps.audit.record(
                "code_run",
                caller=deps.caller,
                run_id=run.run_id,
                pr=run.pr,
                inputs={
                    "throwaway_id": throwaway_id,
                    "argv_sha256": argv_sha256(config.get("command")),
                    "sandbox": sandbox_mode,
                },
                result={"status": status, "reason": reason},
            )
    except (OSError, ReviewRunError, ValueError):
        _note(
            deps,
            run.run_id,
            "warning",
            "the code_run audit record was not written",
            level="warn",
            code="audit_failed",
        )


def _default_install_runner() -> InstallRunner:
    from .installrun import run_install

    return run_install


def _install_phase(
    deps: StepDeps, run: Run, config: Mapping[str, Any], ctx: RunContext, throwaway_id: str
) -> bool:
    """Step 3a: the install phase, when ``install_command`` is configured. Returns whether the
    command ran and failed (the prompt says so); a start that fails raises ``SandboxSkip`` (the
    whole code run is skipped with the reason). An audit ``install_run`` record and a log line
    follow either way."""
    runner = deps.install_runner or _default_install_runner()
    hosts = tuple(h for h in config.get("install_allow_hosts") or [] if isinstance(h, str))
    status, reason = "failed", "internal"  # what an exception out of the runner records
    outcome: InstallOutcome | None = None
    try:
        outcome = runner(ctx)
        if outcome.kind == "skipped":
            status, reason = "skipped", outcome.reason or "sandbox_unavailable"
        else:
            status, reason = ("ok" if outcome.ok else "failed"), None
    except signals.SignalExit:
        reason = "canceled"
        raise
    finally:
        _audit_install(deps, run, config, throwaway_id, hosts, status, reason)
    assert outcome is not None
    if outcome.kind == "skipped":
        raise sandbox.SandboxSkip(outcome.reason or "sandbox_unavailable")
    if not outcome.ok:
        _note(
            deps,
            run.run_id,
            "warning",
            "the install phase did not end cleanly",
            level="warn",
            code="install_failed",
        )
    return not outcome.ok


def _hosts_sha256(hosts: tuple[str, ...]) -> str:
    """The audit hash of the install allow list: sorted, one per line."""
    return hashlib.sha256("\n".join(sorted(hosts)).encode("ascii")).hexdigest()


def _audit_install(
    deps: StepDeps,
    run: Run,
    config: Mapping[str, Any],
    throwaway_id: str,
    hosts: tuple[str, ...],
    status: str,
    reason: str | None,
) -> None:
    try:
        with signals.deferred(raise_on_exit=False):
            deps.audit.record(
                "install_run",
                caller=deps.caller,
                run_id=run.run_id,
                pr=run.pr,
                inputs={
                    "throwaway_id": throwaway_id,
                    "argv_sha256": argv_sha256(config.get("install_command")),
                    "network": "proxy" if hosts else "none",
                    "hosts_sha256": _hosts_sha256(hosts) if hosts else None,
                },
                result={"status": status, "reason": reason},
            )
    except (OSError, ReviewRunError, ValueError):
        _note(
            deps,
            run.run_id,
            "warning",
            "the install_run audit record was not written",
            level="warn",
            code="audit_failed",
        )


def _default_runner() -> CodeRunner:
    from .codeexec import run_in_throwaway  # codeexec imports this module

    return run_in_throwaway


def run_ok(exit_code: int | None, signal: str | None, timed_out: bool) -> bool:
    """The one rule for ``status: ok``: exit 0, no signal, no timeout."""
    return exit_code == 0 and signal is None and not timed_out


def _ran_status(result: CodeRunInput) -> str:
    return "ok" if run_ok(result.exit_code, result.signal, result.timed_out) else "failed"


def run_step(deps: StepDeps, run: Run, config: Mapping[str, Any]) -> CodeRunInput:
    """Steps 1, 2 to 5 (through the runner) and 6 of the code run for ``run`` (phase
    ``code_run``). Never fails the run for what happens to the code or the throwaway; a signal or
    ``ReviewRunError`` propagates after the throwaway was removed and a ``failed`` audit record
    (``canceled`` or ``internal``) was written. Writes ``code-run.json`` for a skip and records the
    audit ``code_run`` record."""
    decision_ids = [d for d in run.decision_ids if isinstance(d, str)]
    audit_sandbox: str | None = None

    def finish_skip(reason: str, throwaway_id: str | None, *, attempted: bool) -> CodeRunInput:
        result = CodeRunInput.skipped(reason)
        write_code_run_file(deps.run_dir, skipped_doc(reason))
        if attempted:
            _audit(deps, run, config, throwaway_id, "skipped", reason)
        return result

    def failed(throwaway_id: str | None, exc: BaseException) -> None:
        reason = "canceled" if isinstance(exc, signals.SignalExit) else "internal"
        _audit(deps, run, config, throwaway_id, "failed", reason)

    if deps.store.leaked_throwaway_count() >= LEAK_LIMIT:
        return finish_skip("throwaway_leaks", None, attempted=False)
    if config.get("sandbox") == "required" and sandbox.required_unsupported():
        # no throwaway is made for a run that cannot happen (``decide`` stays as the backstop)
        return finish_skip("sandbox_unsupported", None, attempted=True)
    made: Throwaway | None = None
    try:
        if not deps.store.set_throwaway(run.run_id, PENDING, lease=deps.lease):
            raise ReviewRunError("internal", "the run vanished before its throwaway")
        made = create(run.repo, _anchor_sha(run), run.run_id, deps.caller.actor, decision_ids)
        # The id is stored as soon as create returned.
        deps.store.set_throwaway(run.run_id, made.id, lease=deps.lease)
    except CreateSkip as skip:
        try:
            if skip.found is not None:  # a record that is ours but unusable: remove exactly that id
                deps.store.set_throwaway(run.run_id, skip.found, lease=deps.lease)
                _remove_recorded(deps, run, skip.found, decision_ids)
            elif skip.orphan_possible:
                _remove_by_label(deps, run, decision_ids)
            else:
                deps.store.set_throwaway(run.run_id, None, lease=deps.lease, only_if=PENDING)
        except BaseException as exc:  # a store error or a signal: the labeled record must go
            if skip.found is not None:
                _remove_recorded(deps, run, skip.found, decision_ids)
            else:
                _remove_by_label(deps, run, decision_ids)
            failed(skip.found, exc)
            raise
        return finish_skip(skip.reason, skip.found, attempted=skip.reason != "wtctl_missing")
    except BaseException as exc:  # a signal, an unexpected error: the call may have left a record
        if made is not None:
            _remove_recorded(deps, run, made.id, decision_ids)
        else:
            _remove_by_label(deps, run, decision_ids)
        failed(made.id if made is not None else None, exc)
        raise
    try:
        try:
            with sandbox.prepare(
                config,
                str(made.path),
                probe_fn=deps.probe or (lambda: sandbox.probe(host_env=deps.host_env)),
                host_env=deps.host_env,
            ) as plan:
                lowered = [False]

                def started() -> None:
                    """The command runs: the unsandboxed fallback of ``preferred`` is recorded
                    now (once), so a run interrupted later still carries the warning."""
                    if plan.decision.lowered and not lowered[0]:
                        lowered[0] = True
                        deps.store.add_warning(run.run_id, "sandbox_lowered", lease=deps.lease)
                        _note(
                            deps,
                            run.run_id,
                            "warning",
                            f"code run not sandboxed (preferred: no usable {sandbox.host_tool()})",
                            level="warn",
                            code="sandbox_lowered",
                        )

                def note(code: str, message: str) -> None:
                    _note(deps, run.run_id, "warning", message, level="warn", code=code)

                runner = deps.runner or _default_runner()
                ctx = RunContext(
                    made, config, deps.run_dir, run.run_id, plan, deps.host_env, started, note
                )
                install_failed = (
                    _install_phase(deps, run, config, ctx, made.id)
                    if config.get("install_command") is not None
                    else False
                )
                result = runner(ctx)
                if install_failed and result.kind == "ran":
                    result = dataclasses.replace(result, install_failed=True)
                if result.kind == "ran":
                    audit_sandbox = plan.decision.audit_sandbox
                    started()  # a runner that never reported the start (a test double)
        except sandbox.SandboxSkip as skip:
            result = CodeRunInput.skipped(skip.reason)
            if skip.filter_missing:  # bwrap works, the filter does not: said plainly, never lowered
                _note(
                    deps,
                    run.run_id,
                    "warning",
                    sandbox.filter_missing_text(skip.reason),
                    level="warn",
                    code=skip.reason,
                )
        if result.kind == "skipped":
            assert result.reason is not None
            write_code_run_file(deps.run_dir, skipped_doc(result.reason))
        elif result.kind == "ran":  # the runner wrote code-run.json and code-run.txt itself
            _check_ran(deps.run_dir, result)
    except BaseException as exc:
        _remove_recorded(deps, run, made.id, decision_ids)
        failed(made.id, exc)
        raise
    _remove_recorded(deps, run, made.id, decision_ids)
    _audit(
        deps,
        run,
        config,
        made.id,
        _ran_status(result) if result.kind == "ran" else result.kind,
        result.reason,
        audit_sandbox,
    )
    return result


# -- reconcile -------------------------------------------------------------------------------------


def retry_removal(run: Run) -> bool:
    """The removal of the throwaway a terminal (or escalated) run still records, for ``reconcile``
    (which holds the run's lease and clears the column on ``True``). A stored id of wtctl's grammar
    came from this tool's own verified create: it is removed by that id whatever ``wtctl list``
    says (exit 10 means it is gone). Everything wtctl lists under the run's two labels is removed
    too (this also settles the ``pending`` marker), and nothing else. ``False`` when something is
    left, more than ``MAX_LISTED`` records matched, or wtctl could not answer."""
    stored = run.throwaway_id
    by_id = True
    if isinstance(stored, str) and ID_RE.match(stored) is not None:
        by_id = remove(stored, FINALIZER_ACTOR, [])
    by_label, _left = remove_all_ours(run.run_id, FINALIZER_ACTOR, [])
    return by_id and by_label


__all__ = [
    "CodeRunner",
    "RunContext",
    "StepDeps",
    "retry_removal",
    "run_step",
    "skipped_doc",
]
