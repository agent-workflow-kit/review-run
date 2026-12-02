"""``run`` after preflight: run order steps 3 to 7 (issues #17 and #18).

The runner reserves the run id, fires the ``pre-run`` hooks, creates the run record, takes and
renews the run's lease, writes the run files, pre-fetches, builds the manifest and the prompt files,
launches the session through agent-spawn, stores the agent, waits and maps the result onto the run
(``launch`` holds the table). Every failure path ends the run once with its reason and exit code
and removes the prompt files; ``run`` never ends a run it does not hold the lease of.

Seams, each with its owner:

* ``finalize`` (a ``done`` session): the pipeline of ``finalize`` (#19) with ``Options.seams``
  for the checks that other issues own (``meta.production_seams`` supplies them all). While a seam
  is missing the default leaves the run ``running`` in phase ``session`` (its agent and
  ``awaited_run`` stored, so ``show``, ``wait`` and ``reconcile`` can finalize it later) and
  raises ``internal``.
* The code run (phase ``code_run``): the throwaway lifecycle is ``coderun`` (#32), the sandbox
  decision and profile are ``sandbox`` (#33), the runner is ``codeexec`` (#34, the default
  ``Options.code_runner``: ``None``; it reads the output through its pre-opened descriptor and
  writes the final ``code-run.json`` and ``code-run.txt``, #35). The sandbox skips
  (``sandbox_unavailable``, ``sandbox_unsupported``, ``ro_bind_refused``, ``throwaway_failed``,
  ``sandbox_failed``) are real.
* Signals (#27, ``signals``): ``cli`` installs the handlers for ``run``; a signal raises
  ``SignalExit`` at a safe point (store transactions, the terminal transaction, a process start and
  the finalize pipeline are deferred sections). Before the run record exists the unwinding ends
  the in-flight child or hook group and nothing is recorded. After it the cancellation is recorded
  first (``_record_cancel``, called by the gateway before it stops the in-flight child), then the
  launcher gets SIGTERM at its exact PID and at most ``LAUNCH_TERM_GRACE`` (never SIGKILL: one that
  is still alive then leaves the run ``running``, the next finalizer adopts it from
  ``launch.json``) and the waiter SIGKILL at its exact PID; ``_interrupted`` then stops and tears
  down the agent and ends the run ``canceled``. SIGHUP after the launch only stops waiting
  (``Interrupted``) and records nothing. A run whose cleanup could not finish stays ``running``
  with the cancellation recorded for the next finalizer (``show``, ``wait``, ``reconcile``
  (``recovery``), ``cancel``).
* The mapping of an outcome to the printed output and exit code is ``outcome.render_run``, applied
  by ``cli`` to the run this module returns.
"""

from __future__ import annotations

import datetime as dt
import signal
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gateway, hooks, procid, signals
from . import launch as lc
from .audit import AuditWriter, Caller, LogWriter
from .cancel import stop_agent
from .coderun import (
    CodeRunner,
    StepDeps,
    not_configured_doc,
    run_step,
    write_code_run_file,
)
from .ending import Ender, run_inputs, valid_agent_id
from .errors import MAX_DECISION_IDS, ReviewRunError
from .finalize import Seams, finalize_session
from .inputs import compose_prompt, fetch_and_manifest, fetch_comments
from .keeper import RENEW_FAILURES_LIMIT, LeaseKeeper
from .manifest import Manifest
from .meta import production_seams
from .pr_comments import CommentsInput, write_comments_record
from .prefetch import PrefetchFailure, persist_prefetch
from .preflight import RunPlan
from .prompt import (
    CodeRunInput,
    PromptFiles,
    input_paths,
    remove_prompt_files,
    write_prompt_files,
)
from .settings import (
    PluginChanged,
    RunSettings,
    launch_env,
    load_run_settings,
    verify_plugin_dirs,
    write_run_files,
)
from .store import (
    LEASE_RENEW_SECONDS,
    Lease,
    LeaseLostError,
    NewRun,
    Run,
    Store,
    format_time,
    lease_name,
)


class Interrupted(Exception):
    """The waiter ended on a signal (exit 130 or 143): nothing is printed, the run is unchanged."""

    def __init__(self, exit_code: int) -> None:
        super().__init__("interrupted")
        self.exit_code = exit_code


# -- the context ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class FinalizeRequest:
    """What a finalizer needs for a ``done`` session: the run's lease is held by this process and
    ``result`` is the outcome adopted onto the row. ``ender`` ends the run (the closing ``run``
    audit record closes this invocation's pair)."""

    store: Store
    run_id: str
    lease: Lease
    settings: RunSettings
    result: lc.SpawnResult
    ender: Ender
    seams: Seams


FinalizeFn = Callable[["FinalizeRequest"], Run]


def default_finalize(request: FinalizeRequest) -> Run:
    """The finalize pipeline of issue #19. While ``request.seams`` is incomplete it
    raises ``internal`` before changing anything: the run stays ``running`` in phase ``session``
    with its agent stored, so ``show``, ``wait`` and ``reconcile`` can finalize it later."""
    return finalize_session(request.ender, request.result, request.seams)


@dataclass
class Options:
    """What the command line decides beyond the plan."""

    caller: Caller
    flag_hooks: Sequence[str] = ()
    no_wait: bool = False
    finalize: FinalizeFn = default_finalize
    seams: Seams = field(default_factory=production_seams)
    code_runner: CodeRunner | None = None  # None: the real runner (``codeexec``)
    shell: Sequence[str] = hooks.SHELL
    sleep: Callable[[float], None] = time.sleep
    lease_interval: float = float(LEASE_RENEW_SECONDS)


def _now() -> str:
    return format_time(dt.datetime.now(dt.UTC))


# -- pre-run -------------------------------------------------------------------------------------


def _merge_ids(*groups: Sequence[str]) -> list[str]:
    out: list[str] = []
    for group in groups:
        for item in group:
            if item not in out and len(out) < MAX_DECISION_IDS:
                out.append(item)
    return out


def pre_run_hooks(
    plan: RunPlan,
    store: Store,
    audit: AuditWriter,
    opts: Options,
    stored: Sequence[str],
) -> tuple[str, list[str]]:
    """Run order steps 2 (the id) and 3: reserve the run id, run the ``pre-run`` hooks. A veto
    exits 11, an escalation 13 (unless overridden); each writes its audit ``run`` record
    (target: the reserved id and the PR) and no run record exists. Returns the id and the
    decision ids (the caller's and the hooks')."""
    run_id = store.reserve_id()
    settings, facts, request = plan.settings, plan.facts, plan.request
    values = plan.resolved.values
    code = values.get("run_pr_code")
    payload = hooks.pre_run_payload(
        run_id=run_id,
        repo=facts.repo,
        labels=request.labels,
        pr=facts.pr,
        skill=plan.skill,
        mode=plan.mode,
        previous_run=plan.previous.run_id if plan.previous else None,
        head_sha=facts.head_sha,
        pr_facts=facts.run_facts(),
        will_run_code=code is not None,
        code_run_sandbox=None if code is None else code.get("sandbox", "required"),
        override_escalation=request.override_escalation,
        session_sandbox=str(settings.value("sandbox")),
        subagents=settings.value("subagents") is True,
        permission_profile=settings.profile_kind,
        setting_sources=list(settings.value("setting_sources")),
        sizes={
            "additions": facts.additions,
            "deletions": facts.deletions,
            "changed_files": facts.changed_files,
        },
        actor=opts.caller.actor,
        decision_ids=list(opts.caller.decision_ids),
    )
    specs = hooks.specs_for("pre-run", values.get("hooks"), stored)
    result = hooks.run_pre_run(
        specs,
        payload,
        object_id=run_id,
        override_escalation=request.override_escalation,
        shell=opts.shell,
    )
    if result.outcome != "continue":
        record_inputs = {
            "head_sha": facts.head_sha,
            "config_sha256": settings.config_sha256,
            "skill": plan.skill,
            "previous_run": plan.previous.run_id if plan.previous else None,
            "permission_profile_sha256": settings.profile_sha256,
            "session_sandbox": str(settings.value("sandbox")),
            "setting_sources": list(settings.value("setting_sources")),
            "plugin_dirs_sha256": settings.plugin_dirs_sha256
            if len(settings.plugin_dirs) > 1
            else None,
            "override_escalation": request.override_escalation,
        }
        audit.append(
            hooks.pre_run_audit_record(opts.caller, result, run_id, facts.pr, record_inputs)
        )
        ids = _merge_ids(opts.caller.decision_ids, result.decision_ids)
        code_name = "vetoed" if result.outcome == "veto" else "escalated"
        raise ReviewRunError(
            code_name,
            f"a pre-run hook {'vetoed' if code_name == 'vetoed' else 'escalated'} the run",
            hook="pre-run",
            decision_ids=ids or None,
        )
    return run_id, _merge_ids(opts.caller.decision_ids, result.decision_ids)


# -- the run -------------------------------------------------------------------------------------


class SessionFlow:
    """What ``run`` and ``resume`` share for one run in this process: the store, the lease, the
    audit pair, the ender and the steps that follow a started session (adopting its result,
    waiting, finalizing)."""

    def __init__(
        self,
        store: Store,
        audit: AuditWriter,
        log: LogWriter,
        opts: Options,
        run_id: str,
        lease: Lease,
        keeper: LeaseKeeper,
        attempt_id: str,
        root: Path,
        settings: RunSettings,
        ender: Ender,
    ) -> None:
        self.store, self.audit, self.log = store, audit, log
        self.opts, self.run_id, self.lease, self.keeper = opts, run_id, lease, keeper
        self.attempt_id, self.root = attempt_id, root
        self.run_dir = store.run_dir(run_id)
        self.settings = settings
        self.ender = ender
        self.launched = False  # set once the launcher may exist: later failures leave the run

    # -- reading, logging and ending (see ``ending.Ender``)

    def row(self) -> Run:
        return self.ender.row()

    def note(self, event: str, message: str, **kw: Any) -> None:
        self.ender.note(event, message, **kw)

    def check_lease(self) -> None:
        self.ender.check_lease()

    def end(self, *args: Any, **kw: Any) -> tuple[Run, bool]:
        return self.ender.end(*args, **kw)

    def deliver(self) -> None:
        self.ender.deliver()

    def warn(self, code: str) -> None:
        self.ender.warn(code)

    def end_failed(self, reason: str, exit_code: int, failure: dict[str, Any] | None = None) -> Run:
        return self.ender.end_failed(reason, exit_code, failure)

    # -- the steps

    def canceled_row(self) -> Run | None:
        """When a cancellation is recorded, end the run ``canceled`` (``cancel`` and the signals
        record one; this process only honors it)."""
        run = self.row()
        if run.cancel_requested_at is None:
            return None
        return self.end_failed("canceled", run.cancel_exit_code or 143)

    def adopt(self, agent: lc.SpawnResult) -> Run:
        """Store ``agent_id``, ``csession_id`` and ``awaited_run`` in one transaction. A result
        that names another agent, session or run than the stored ones never overwrites them."""
        self.check_lease()
        run = self.row()
        awaited = agent.run_number if agent.final else agent.agent_run
        if (
            (run.agent_id is not None and run.agent_id != agent.agent_id)
            or (run.csession_id is not None and run.csession_id != agent.csession_id)
            or (run.awaited_run is not None and (awaited is None or awaited < run.awaited_run))
        ):
            raise ReviewRunError("internal", "the result is not the stored session's")
        if not self.store.update_fields(
            self.run_id,
            run.key,
            lease=self.lease,
            agent_id=agent.agent_id,
            csession_id=agent.csession_id,
            awaited_run=run.awaited_run if run.awaited_run is not None else awaited,
        ):
            raise ReviewRunError("internal", "the run changed while its agent was stored")
        return self.row()

    def apply(self, disposition: lc.Disposition) -> Run | None:
        """Apply a mapping row. ``None`` means the run continues (a started session)."""
        kind = disposition.kind
        if kind == "started":
            if disposition.agent is None:
                raise ReviewRunError("internal", "a started session without a result")
            self.adopt(disposition.agent)
            return None
        agent = disposition.agent
        if kind in ("finalize", "escalate"):
            if agent is None:
                raise ReviewRunError("internal", "a session outcome without a result")
            self.adopt(agent)
        if kind == "finalize":
            assert agent is not None
            # Finalize is not interrupted: a signal waits for it and the run's own outcome and
            # exit code stand (interface.md, Signals).
            with signals.deferred(raise_on_exit=False):
                finished = self.opts.finalize(
                    FinalizeRequest(
                        self.store,
                        self.run_id,
                        self.lease,
                        self.settings,
                        agent,
                        self.ender,
                        self.opts.seams,
                    )
                )
            signals.ignore_rest()
            return finished
        if kind == "escalate":
            assert agent is not None and disposition.reason and disposition.exit_code
            return self.ender.escalate(agent, disposition.reason, disposition.exit_code)
        if kind == "interrupted":
            raise Interrupted(disposition.exit_code or 143)
        return self.ender.apply_failure(disposition)

    def wait_for_session(self) -> Run:
        """The blocking ``agent-spawn wait`` of a started session, then its mapping (``apply``).
        Returns the run as stored; raises ``Interrupted`` for a waiter ended by a signal and
        ``lower_failed`` (exit 12, the run unchanged) when every wait attempt failed."""
        run = self.row()
        if run.agent_id is None:
            raise ReviewRunError("internal", "the started session has no stored agent")
        self.check_lease()
        disposition = lc.wait_session(
            run.agent_id,
            self.run_dir,
            timeout=lc.wait_timeout_seconds(self.settings),
            sleep=self.opts.sleep,
            csession_id=run.csession_id,
            awaited_run=run.awaited_run,
        )
        ended = self.apply(disposition)
        return self.row() if ended is None else ended


class _Flow(SessionFlow):
    """The state of one ``run`` in this process (see ``SessionFlow``)."""

    def __init__(
        self,
        plan: RunPlan,
        store: Store,
        audit: AuditWriter,
        log: LogWriter,
        opts: Options,
        run_id: str,
        lease: Lease,
        keeper: LeaseKeeper,
        attempt_id: str,
        root: Path,
    ) -> None:
        self.plan = plan
        self.hooks_config = plan.resolved.values.get("hooks")
        ender = Ender(
            store,
            run_id,
            lease,
            audit,
            log,
            opts.caller,
            plan.settings,
            attempt_id=attempt_id,
            override=plan.request.override_escalation,
            hooks_config=self.hooks_config,
            shell=opts.shell,
            lost=keeper.lost.is_set,
            teardown_actor=plan.request.actor,
        )
        super().__init__(
            store, audit, log, opts, run_id, lease, keeper, attempt_id, root, plan.settings, ender
        )

    def prefetch_and_prompt(self) -> tuple[PromptFiles, Manifest] | Run:
        """Run order steps 5 and 6 and the prompt: pre-fetch, manifest, prompt files. Returns the
        ended run when a step failed."""
        values = self.plan.resolved.values
        facts = self.plan.facts
        try:
            fetched, manifest, previous = fetch_and_manifest(self.plan, self.store, self.settings)
        except PrefetchFailure as exc:
            return self.end_failed(exc.reason, exc.exit_code, exc.failure())
        run = self.row()
        if not persist_prefetch(self.store, self.run_id, run.key, facts, fetched, lease=self.lease):
            if (ended := self.canceled_row()) is not None:  # refused: a cancellation is recorded
                return ended
            return self.row()  # another process moved the row: its state stands
        if (ended := self.canceled_row()) is not None:
            return ended
        comments: CommentsInput | None = None
        try:
            comments = fetch_comments(self.plan, self.settings)
        except PrefetchFailure as exc:  # pr_comments: required, and the read failed
            return self.end_failed(exc.reason, exc.exit_code, exc.failure())
        if comments is not None:
            write_comments_record(self.run_dir, comments)
            for code in comments.warnings():
                self.warn(code)
            if (ended := self.canceled_row()) is not None:
                return ended
        code_input: CodeRunInput | None = None
        if values.get("run_pr_code") is not None:
            ended = self.code_run_step(values["run_pr_code"])
            if isinstance(ended, Run):
                return ended
            code_input = ended
        else:
            write_code_run_file(self.run_dir, not_configured_doc())  # written in every case
        files = compose_prompt(
            self.plan,
            run_id=self.run_id,
            fetched=fetched,
            manifest=manifest,
            previous=previous,
            code_run=code_input,
            settings=self.settings,
            comments=comments,
        )
        write_prompt_files(self.run_dir, files, manifest)
        return files, manifest

    def code_run_step(self, config: dict[str, Any]) -> CodeRunInput | Run:
        """Run order step 6 (phase ``code_run``): the throwaway and the runner (``coderun``).
        Returns what the prompt says, or the ended run for a recorded cancellation."""
        self.check_lease()
        run = self.row()
        if not self.store.advance_phase(self.run_id, run.key, "code_run", lease=self.lease):
            return self.canceled_row() or self.row()
        self.note("phase_change", "phase code_run", phase="code_run")
        deps = StepDeps(
            self.store,
            self.lease,
            self.audit,
            self.log,
            self.opts.caller,
            self.run_dir,
            runner=self.opts.code_runner,
            sleep=self.opts.sleep,
        )
        result = run_step(deps, self.row(), config)
        if (ended := self.canceled_row()) is not None:
            return ended
        return result

    def launch(self, files: PromptFiles) -> lc.Disposition | Run:
        """Run order step 7, first half: the plugin hash, the argv, the launcher. Returns the
        disposition of its answer, or the ended run for a failure that needs none."""
        s = self.settings
        self.check_lease()
        run = self.row()
        if not self.store.advance_phase(self.run_id, run.key, "session", lease=self.lease):
            return self.row()
        self.note("phase_change", "phase session", phase="session")
        try:
            verify_plugin_dirs(s)
        except PluginChanged:
            failure = lc.failure_object(None, "plugin_changed")
            return self.end_failed("launch_failed", 12, failure)
        if (ended := self.canceled_row()) is not None:
            return ended
        argv = lc.launch_argv(
            s,
            repo=run.repo,
            pr=run.pr,
            run_id=self.run_id,
            run_dir=self.run_dir,
            input_paths=input_paths(self.run_dir, files),
            labels=self.plan.request.labels,
            actor=self.plan.request.actor,
            decision_ids=run.decision_ids,
        )
        self.check_lease()
        key = self.row().key
        if not self.store.update_fields(
            self.run_id, key, lease=self.lease, no_cancel=True, launch_started_at=_now()
        ):
            if (ended := self.canceled_row()) is not None:  # recorded since the check above
                return ended
            return self.row()  # another process moved the row: its state stands
        self.launched = True

        def started(pid: int) -> None:
            ident = procid.identity_of(pid)
            self.store.update_fields(
                self.run_id,
                key,
                lease=self.lease,
                launcher_pid=pid,
                launcher_start=None if ident is None else ident.start,
            )

        try:
            done = gateway.run(
                argv,
                timeout=lc.LAUNCH_TIMEOUT,
                env=launch_env(s),
                on_start=started,
                # a signal: SIGTERM to the launcher's exact PID, then the grace (never SIGKILL)
                signal_stop=gateway.SignalStop(
                    signal.SIGTERM,
                    lc.LAUNCH_TERM_GRACE,
                    # SIGHUP only stops waiting: a launcher whose result file already says the
                    # session started is let finish (the SIGTERM would stop that session, #138)
                    spare_on_hangup=lambda: lc.launch_started(self.run_dir / lc.LAUNCH_FILE),
                ),
            )
        except gateway.ToolMissing as exc:
            return self.end_failed(
                "launch_failed", 12, lc.failure_object("agent-spawn", exc.lower_code)
            )
        except gateway.GatewayError as exc:
            found = lc.interpret_file(self.run_dir / lc.LAUNCH_FILE)
            if found is None:
                # The launcher was ended by the gateway (a timeout, too much output) and left no
                # usable launch.json: an agent may exist. The run stays ``running`` so that
                # ``reconcile`` adopts it by its labels (label recovery, ``recovery``). A
                # launch.json that holds an error envelope or a result is adopted below, like
                # stdout.
                raise ReviewRunError(
                    "failed",
                    f"agent-spawn failed ({exc.lower_code})",
                    reason="lower_failed",
                    tool="agent-spawn",
                    lower_code=exc.lower_code,
                ) from None
            return lc.map_launch(found, found.exit_code)
        finally:
            remove_prompt_files(self.run_dir)  # agent-spawn copied them at classification
        found = lc.interpret(done.returncode, done.stdout, self.run_dir / lc.LAUNCH_FILE)
        return lc.map_launch(found, done.returncode)


def run_review(plan: RunPlan, root: Path, opts: Options) -> Run:
    """Run order steps 3 to 7 for a planned run; returns the run as stored when this process is
    done with it: ended (``done`` through the finalize seam, ``escalated``, ``failed``) or, for
    ``--no-wait``, ``running`` with its session started. Raises ``ReviewRunError`` for a veto
    (11), an escalation (13), a ``lower_failed`` wait (12, the run unchanged) and ``internal``."""
    stored = hooks.add_flag_hooks([], opts.flag_hooks)
    audit, log = AuditWriter(root), LogWriter(root)
    with Store.open(root) as store:
        run_id, decision_ids = pre_run_hooks(plan, store, audit, opts, stored)
        facts, settings = plan.facts, plan.settings
        # The run record, the lease, the keeper and the audit pair come into being together: a
        # signal waits for the end of this block (``_drive`` raises it first thing). One that
        # arrives right after the block is an ``except SignalExit`` of this same ``try``.
        lease: Lease | None = None
        keeper: LeaseKeeper | None = None
        flow: _Flow | None = None
        try:
            with signals.deferred(raise_on_exit=False):
                run = store.create_run(
                    NewRun(
                        run_id=run_id,
                        pr=facts.pr,
                        repo=facts.repo,
                        head_sha=facts.head_sha,
                        mode=plan.mode,
                        skill=plan.skill,
                        labels=plan.request.labels,
                        previous_run=plan.previous.run_id if plan.previous else None,
                        hooks=tuple(stored),
                        actor=opts.caller.actor,
                        decision_ids=tuple(decision_ids),
                        config_sha256=settings.config_sha256,
                    )
                )
                lease = store.acquire_lease(lease_name(run_id))
                if lease is None:  # a fresh id: nobody else can hold it
                    raise ReviewRunError("internal", "the new run's lease is taken")
                keeper = LeaseKeeper(root, lease, opts.lease_interval)
                keeper.start()
                attempt = audit.begin(
                    "run",
                    caller=opts.caller,
                    run_id=run_id,
                    pr=facts.pr,
                    inputs=run_inputs(run, settings, override=plan.request.override_escalation),
                )
                flow = _Flow(plan, store, audit, log, opts, run_id, lease, keeper, attempt, root)
            return _drive(flow)
        except signals.SignalExit as sig:
            if flow is None:
                raise
            return _interrupted(flow, sig)  # the window between the section and ``_drive``
        finally:
            signals.ignore_rest()  # the lease is released whatever arrives now
            if keeper is not None:
                keeper.stop()
            if lease is not None:
                store.release_lease(lease)


def _drive(flow: _Flow) -> Run:
    """Steps 4 (the run files) to 7 and the wait; every ending goes through ``flow.end``."""
    try:
        signals.checkpoint()  # a signal that arrived while the run came into being
        with signals.on_exit(lambda sig: _record_cancel(flow, sig)):
            return _run_steps(flow)
    except Interrupted:
        raise
    except signals.SignalExit as sig:
        return _interrupted(flow, sig)
    except Exception as exc:
        if flow.launched:
            # The session may exist: whatever failed (a store error included), the run stays
            # ``running`` for ``reconcile`` and nothing is torn down.
            if isinstance(exc, ReviewRunError):
                raise
            raise ReviewRunError("internal", "unexpected error after the launch") from None
        if isinstance(exc, LeaseLostError):
            raise
        # An unexpected failure before the launcher ran ends the run once, never a crash loop.
        try:
            return flow.end_failed("internal", 12)
        except Exception:
            raise ReviewRunError("internal", "unexpected error") from None
    finally:
        remove_prompt_files(flow.run_dir)


def _run_steps(flow: _Flow) -> Run:
    """The steps of ``_drive`` that a signal unwinds."""
    write_run_files(flow.run_dir, flow.plan.settings, flow.plan.profile)
    # The run reads its own stored files from here on, never the plan in memory.
    flow.settings = load_run_settings(flow.run_dir)
    flow.ender.settings = flow.settings
    ready = flow.prefetch_and_prompt()
    if isinstance(ready, Run):
        return ready
    files, _manifest = ready
    launched = flow.launch(files)
    if isinstance(launched, Run):
        return launched
    ended = flow.apply(launched)
    if ended is not None:
        return ended
    if flow.opts.no_wait:
        return flow.row()
    return flow.wait_for_session()


def _record_cancel(flow: SessionFlow, sig: signals.SignalExit) -> None:
    """Record the cancellation of a signal (the run's recorded cancellation stands when there is
    one). Called by the gateway before it stops the in-flight child, and again by ``_interrupted``
    (idempotent). SIGHUP after the launch records nothing: the session keeps running."""
    code = int(sig.code) if isinstance(sig.code, int) else 143
    run = flow.row()
    if run.state != "running" or run.cancel_requested_at is not None:
        return
    if sig.hangup and flow.launched:
        return
    flow.store.request_cancel(flow.run_id, run.key, actor=flow.opts.caller.actor, exit_code=code)


def _launcher_alive(run: Run) -> bool:
    """Whether the launcher this run started is still alive (stored PID and start time)."""
    if run.launcher_pid is None or run.launcher_start is None:
        return False
    ident = procid.ProcIdentity(run.launcher_pid, run.launcher_start)
    return procid.check(ident) is True


def _interrupted(flow: SessionFlow, sig: signals.SignalExit) -> Run:
    """A signal reached ``run`` after the run record exists (interface.md, Signals). Every child
    the gateway started (the launcher, the waiter, a hook) was stopped while the exception
    unwound (the cancellation was recorded first); further signals are ignored from here on.
    Returns the run when it ended, raises ``Interrupted`` (exit 130 or 143, nothing printed) when
    it stays as it is: SIGHUP after the launch, a launcher that ignored SIGTERM for the whole
    grace and is still alive, an agent that is still live."""
    code = int(sig.code) if isinstance(sig.code, int) else 143
    run = flow.row()
    if run.state != "running":
        return run  # the run ended (this signal came late or another process ended it)
    if run.cancel_requested_at is None:
        _record_cancel(flow, sig)
        run = flow.row()
        if run.state != "running":
            return run
        if run.cancel_requested_at is None:
            # SIGHUP after the launch (the session keeps running) or finalize began elsewhere
            raise Interrupted(code)
    if flow.launched and _launcher_alive(run):
        raise Interrupted(code)  # never SIGKILLed: the next finalizer adopts it from launch.json
    return _end_canceled(flow, code)


def _launch_agent(flow: SessionFlow) -> tuple[str | None, str | None]:
    """The agent id (and session id) the launcher's result file names, when the run has none
    stored (the launcher was ended after it started the agent)."""
    found = lc.interpret_file(flow.run_dir / lc.LAUNCH_FILE)
    if found is None:
        return None, None
    agent_id = found.agent_id or (found.envelope.agent_id if found.envelope else None)
    csession = found.csession_id if found.envelope is None else None
    return valid_agent_id(agent_id), csession


def _end_canceled(flow: SessionFlow, code: int) -> Run:
    """With the cancellation recorded: stop a live agent, then end the run ``canceled`` (the
    terminal transaction, hooks and the teardown of the parked agent are ``Ender.apply_failure``).
    A stop that fails or an agent that stays live leaves the run ``running`` with the
    cancellation recorded: the next finalizer ends it."""
    run = flow.row()
    agent_id = valid_agent_id(run.agent_id)
    csession = run.csession_id if agent_id else None
    if agent_id is None and flow.launched:
        agent_id, csession = _launch_agent(flow)
    verdict: str | None = None
    try:
        if agent_id is not None:
            verdict = lc.check_parked(
                agent_id, run_id=run.run_id, pr=run.pr, repo=run.repo, csession_id=csession
            )
            if verdict == "live":
                stop_agent(agent_id, flow.opts.caller.actor)
                verdict = lc.check_parked(
                    agent_id, run_id=run.run_id, pr=run.pr, repo=run.repo, csession_id=csession
                )
            if verdict in ("live", "failed"):
                raise Interrupted(code)
    except ReviewRunError:
        raise Interrupted(code) from None
    ended = flow.ender.apply_failure(
        lc.Disposition("fail", "canceled", code, teardown_agent=agent_id),
        verdict="mismatch" if verdict == "mismatch" else None,
    )
    return ended


__all__ = [
    "FinalizeRequest",
    "Interrupted",
    "LeaseKeeper",
    "Options",
    "RENEW_FAILURES_LIMIT",
    "SessionFlow",
    "default_finalize",
    "pre_run_hooks",
    "run_inputs",
    "run_review",
]
