"""``run --dry-run``: the plan of one run, printed (issue #15; interface.md, ``run``).

Run order steps 1 and 2 already ran (``preflight.plan_run``). This module adds the pre-fetch reads,
the manifest and the prompt, built by the same functions a real run uses (``inputs``), and the
document of ``schemas/cli/run-dry-run.json``. It writes no run row or audit record by
contract (no run id,
no log record, no hook, no launch and no code run). The prompt and inputs go to a private
directory under ``<state root>/tmp/`` that is removed whatever happens.

A failure of the pre-fetch or the manifest (``prefetch_failed``, ``stale_head``, ``too_large``) is
not an error of the dry run: it is the plan's ``would_fail`` with ``would_exit`` 12, and the dry run
itself exits 0. Its manifest, coverage and sizes are then empty (nothing was built).

Any other failure while the plan is built (an unreadable guidelines file, a prompt that does not
fit, a write error) is the plan's ``would_fail`` ``["internal"]``, as a real run ends ``internal``
(exit 12) there. A SIGTERM unwinds (exit 143) so the scratch directory is still removed.

The store is checked first, in every dry run (``check_store_compatible``): a real run opens it
after step 2 whatever the plan needs, so a newer schema (``schema_newer``) or an unsafe file
(``state_unsafe``) ends the dry run as the real run ends (exit 12, the command's error envelope).
The check is read-only and creates, migrates and chmods nothing.

The code-run plan is computed next: the prompt says what it decides (the skip a real run would
report, else a fixed not-run line; ``CodeRunInput.for_dry_run``). It runs the bubblewrap probe
(read-only, through the gateway) and decides the sandbox skip with ``sandbox.decide``, the
function a real run uses. ``tools`` lists the sibling tools steps 1 and 2 resolved, then ``bwrap``
(whatever ``would_skip`` is).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import launch as lc
from . import sandbox
from .errors import ExitCode, ReviewRunError
from .inputs import compose_prompt, fetch_and_manifest, fetch_comments
from .prefetch import PrefetchFailure
from .preflight import PLACEHOLDER_RUN_ID, RunPlan, scratch_dir
from .prompt import CodeRunInput, input_paths, write_prompt_files
from .sanitizer import sanitize_inline
from .store import Store, check_store_compatible, peek_leaked_throwaway_count
from .throwaway import LEAK_LIMIT

SCHEMA_VERSION = 1
_EMPTY_COVERAGE: dict[str, Any] = {
    "status": "full",
    "reviewed": [],
    "skipped": [],
    "ignored_ids": 0,
}
_EMPTY_SIZES = {"files": 0, "diff_bytes": 0, "provided_bytes": 0, "provided_files": 0}


def _store_skip(plan: RunPlan, root: Path) -> str | None:
    """The skip reasons that come before the sandbox, in a real run's order: the leak cap (read
    through a read-only connection that creates, migrates and chmods nothing; an unreadable or
    older store gives no reason, an unsafe or newer one is the command's error) and a missing
    ``wtctl`` (found by preflight)."""
    if peek_leaked_throwaway_count(root) >= LEAK_LIMIT:
        return "throwaway_leaks"
    return "wtctl_missing" if plan.wtctl_missing else None


def _sandbox_facts(
    config: Mapping[str, Any], host_env: Mapping[str, str] | None
) -> tuple[sandbox.Probe | None, str | None]:
    """The probe (None when the mode never probes) and the sandbox-derived skip reason, decided by
    the function a real run uses (``sandbox.decide``) over one probe, then the ``ro_binds`` checks
    ``sandbox.prepare`` makes once a sandbox is chosen (``open_ro_binds`` only opens ``O_PATH``
    descriptors and closes them at once; the throwaway does not exist, so an entry inside it
    cannot be refused here)."""
    found: list[sandbox.Probe] = []

    def probe_once() -> sandbox.Probe:
        found.append(sandbox.probe(host_env=host_env))
        return found[0]

    try:
        decision = sandbox.decide(str(config.get("sandbox", "required")), probe_once)
    except sandbox.SandboxSkip as skip:
        return (found[0] if found else None), skip.reason
    if decision.sandboxed:
        entries = [str(e) for e in config.get("ro_binds") or []]
        try:
            sandbox.check_ro_binds_for(decision, entries, host_env)
        except sandbox.RoBindRefused:
            return (found[0] if found else None), "ro_bind_refused"
    return (found[0] if found else None), None


def code_run_plan(
    plan: RunPlan, root: Path, host_env: Mapping[str, str] | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """What the code-run step would do, and the ``bwrap`` tool found on the way: the
    bubblewrap probe (read-only: ``--version``, ``--help`` and a trial of the profile around
    ``true``, all through the gateway; not run for ``sandbox: off``, as a real run does not probe
    then) and the first skip reason in a real run's order: ``throwaway_leaks``, ``wtctl_missing``,
    then the sandbox's (``sandbox_unavailable``, ``sandbox_unsupported``, ``ro_bind_refused``).
    None configured is ``not_applicable`` with no skip. The reasons only a live run can meet
    (``throwaway_refused``, ``ref_unavailable``, ``throwaway_failed``, ``sandbox_failed``) are
    never reported."""
    config = plan.resolved.values.get("run_pr_code")
    if config is None:
        return _not_configured(), []
    found, sandbox_skip = _sandbox_facts(config, host_env)
    tools: list[dict[str, Any]] = []
    if found is not None and (found.state != "unsupported" or found.path is not None):
        name = "sandbox-exec" if found.mechanism == "seatbelt" else "bwrap"
        tools.append({"name": name, "path": found.path, "version": found.version})
    return {
        "configured": True,
        "sandbox": config.get("sandbox", "required"),
        "sandbox_probe": "not_applicable" if found is None else found.state,
        "would_skip": _store_skip(plan, Path(root)) or sandbox_skip,
    }, tools


def _not_configured() -> dict[str, Any]:
    return {
        "configured": False,
        "sandbox": None,
        "sandbox_probe": "not_applicable",
        "would_skip": None,
    }


def _unknown_code_run_plan(plan: RunPlan) -> dict[str, Any]:
    """The plan when its facts could not be gathered (``would_fail`` has ``internal``)."""
    config = plan.resolved.values.get("run_pr_code")
    if config is None:
        return _not_configured()
    return {
        "configured": True,
        "sandbox": config.get("sandbox", "required"),
        "sandbox_probe": "unknown",
        "would_skip": None,
    }


def _prompt_code_run(plan: RunPlan, code_plan: dict[str, Any]) -> CodeRunInput:
    """What the prompt says about the code run: nothing configured is the real run's own line; a
    configured one is the skip a real run would report now, else the fixed not-run line (also
    when the facts are unknown, ``would_skip`` being ``None`` then)."""
    if not code_plan["configured"]:
        return CodeRunInput.not_configured()
    return CodeRunInput.for_dry_run(code_plan["would_skip"])


def _build(
    plan: RunPlan,
    root: Path,
    run_dir: Path,
    store: Store | None,
    code_run: CodeRunInput,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int], list[str], list[str]]:
    fetched, manifest, previous = fetch_and_manifest(plan, store)
    comments = fetch_comments(plan)  # a read of its own; nothing is stored
    with scratch_dir(Path(root)) as scratch:
        files = compose_prompt(
            plan,
            run_id=PLACEHOLDER_RUN_ID,
            fetched=fetched,
            manifest=manifest,
            previous=previous,
            comments=comments,
            code_run=code_run,
        )
        write_prompt_files(scratch, files, manifest)  # the same writer a run uses
    argv = lc.launch_argv(
        plan.settings,
        repo=plan.repo,
        pr=plan.pr,
        run_id=PLACEHOLDER_RUN_ID,
        run_dir=run_dir,
        input_paths=input_paths(run_dir, files),
        labels=plan.request.labels,
        actor=plan.request.actor,
        decision_ids=plan.request.decision_ids,
    )
    sizes = manifest.sizes(len(fetched.diff.encode("utf-8", errors="surrogatepass")))
    warnings = [] if comments is None else list(comments.warnings())
    return manifest.to_json(), manifest.coverage_preview(), sizes, argv, warnings


def build_plan(
    plan: RunPlan, root: Path, host_env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """The dry-run document for ``plan``. Reads through forgectl and ``pr-comment draft new`` and
    (with ``--previous``) the stored review; writes only into a scratch directory it removes."""
    run_dir = Path(root) / "runs" / PLACEHOLDER_RUN_ID  # the argv's shape; nothing is created
    manifest_json: list[dict[str, Any]] = []
    coverage: dict[str, Any] = {"status": "full", "reviewed": [], "skipped": [], "ignored_ids": 0}
    sizes: dict[str, int] = {"files": 0, "diff_bytes": 0, "provided_bytes": 0, "provided_files": 0}
    argv: list[str] = []
    would_fail: list[str] = []
    warnings: list[str] = []
    code_failed = False
    # A real run opens (and migrates) the store after step 2 whatever it needs from it: the dry
    # run ends as it does for a newer schema or an unsafe file, with nothing created (#137).
    check_store_compatible(root)
    try:
        code_plan, tools = code_run_plan(plan, root, host_env)
    except ReviewRunError:
        raise  # state_unsafe, schema_newer: the command's error envelope, not a plan outcome
    except Exception:  # a real run ends ``internal`` here too; its facts are then unknown
        code_failed = True
        code_plan, tools = _unknown_code_run_plan(plan), []
    code_run = _prompt_code_run(plan, code_plan)
    try:
        # A signal unwinds through the scratch directory's ``finally`` (``run`` is guarded by
        # ``signals.guarded``; the guard ignores a second signal during the removal).
        if plan.previous is None:
            built = _build(plan, root, run_dir, None, code_run)
        else:
            with Store.open(Path(root)) as store:  # a store error is the command's (below)
                built = _build(plan, root, run_dir, store, code_run)
        manifest_json, coverage, sizes, argv, warnings = built
    except PrefetchFailure as exc:
        would_fail = [exc.reason]
    except ReviewRunError:
        raise  # state_unsafe, schema_newer, ...: the command's error envelope, not a plan outcome
    except Exception:  # a real run ends ``internal`` (the runner's catch-all) wherever this fails
        would_fail = ["internal"]
    if code_failed and "internal" not in would_fail:
        would_fail.append("internal")
    would_exit = ExitCode.FAILED if would_fail else ExitCode.OK
    return {
        "schema_version": SCHEMA_VERSION,
        "dry_run": True,
        "pr": plan.pr,
        "repo": plan.repo,
        "skill": plan.skill,
        "mode": plan.mode,
        "previous_run": plan.previous.run_id if plan.previous else None,
        "head_sha": plan.facts.head_sha,
        "settings": plan.settings.document()["settings"],
        "launch_argv": argv,
        "plugin_dirs": list(plan.settings.plugin_dirs),
        "tools": [{"name": t.name, "path": t.path, "version": t.version} for t in plan.tools]
        + tools,
        "manifest": manifest_json,
        "coverage_preview": coverage,
        "sizes": sizes,
        "code_run_plan": code_plan,
        "would_fail": would_fail,
        "would_exit": int(would_exit),
        "warnings": warnings,
    }


def _s(value: object, limit: int = 200) -> str:
    return sanitize_inline("" if value is None else str(value), limit)


def human_plan(doc: dict[str, Any]) -> str:
    """The plan for a terminal: every value from the PR or the config goes through
    ``sanitize_inline`` (control, format and look-alike characters are marked)."""
    lines = [f"dry run of {_s(doc['pr'])}: would exit {doc['would_exit']}"]
    for key in ("repo", "skill", "mode", "head_sha", "previous_run"):
        if doc[key] is not None:
            lines.append(f"{key.replace('_', ' ')}: {_s(doc[key])}")
    if doc["would_fail"]:
        lines.append("would fail: " + " ".join(_s(r) for r in doc["would_fail"]))
    lines.append("settings:")
    for item in doc["settings"]:
        value = json.dumps(item["value"], ensure_ascii=True, sort_keys=True)
        lines.append(f"  {_s(item['key'])} = {_s(value, 120)} ({_s(item['origin'])})")
    for directory in doc["plugin_dirs"]:
        lines.append(f"plugin dir: {_s(directory, 400)}")
    if doc["launch_argv"]:
        lines.append("launch: " + " ".join(_s(a, 400) for a in doc["launch_argv"]))
    sizes = doc["sizes"]
    lines.append(
        f"sizes: {sizes['files']} files, diff {sizes['diff_bytes']} bytes, "
        f"provided {sizes['provided_files']} files / {sizes['provided_bytes']} bytes"
    )
    coverage = doc["coverage_preview"]
    lines.append(
        f"coverage preview: {coverage['status']}, {len(coverage['reviewed'])} reviewed, "
        f"{len(coverage['skipped'])} skipped"
    )
    for skip in coverage["skipped"]:
        lines.append(f"  skipped {_s(skip['file'])}: {_s(skip['reason'])}")
    lines.append(f"manifest ({len(doc['manifest'])}):")
    for entry in doc["manifest"]:
        old = f" (from {_s(entry['old_path'], 400)})" if entry["old_path"] else ""
        lines.append(
            f"  {_s(entry['file'])} {_s(entry['status'])} {_s(entry['disposition'])} "
            f"{entry['bytes']} bytes {_s(entry['path'], 400)}{old}"
        )
    code = doc["code_run_plan"]
    if code["configured"]:
        skip = "none" if code["would_skip"] is None else _s(code["would_skip"])
        lines.append(
            f"code run: configured, sandbox {_s(code['sandbox'])}, "
            f"probe {_s(code['sandbox_probe'])}, would skip {skip}"
        )
    else:
        lines.append("code run: not configured")
    if doc["tools"]:
        lines.append("tools:")
        for tool in doc["tools"]:
            path = "missing" if tool["path"] is None else _s(tool["path"], 400)
            version = "" if tool["version"] is None else f" {_s(tool['version'], 64)}"
            lines.append(f"  {_s(tool['name'])} {path}{version}")
    for code_name in doc["warnings"]:
        lines.append(f"warning: {_s(code_name)}")
    return "\n".join(lines) + "\n"
