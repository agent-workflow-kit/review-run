"""Real envelopes and states for the questions of review-watch#37 (issue #42 note for #28/#26/#27).

Marker ``live`` only. Same fixture and isolation as the headless suite. The tests print every
observed envelope (run with ``-s``) so docs/live-tests.md can record them, and assert only what
the interface promises (exit codes and closed codes), never the model's behavior. Billed cases are
a few cents each (haiku); nothing is posted to any pull request.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import validate_against
from tests.live import rt_harness as rt
from tests.live.test_headless_cases import (
    NEEDS_INPUT_GUIDELINES,
    make_plugin,
    write_private,
)

OBSERVED: dict[str, Any] = {}


def note(key: str, value: Any) -> None:
    OBSERVED[key] = value
    print(f"OBSERVED {key}: {json.dumps(value, sort_keys=True)}")


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[rt.Live]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    env = rt.make_live(tmp_path_factory.mktemp("rr-live-env"))
    try:
        yield env
    finally:
        rt.shutdown(env)


def envelope(cli: rt.Cli) -> dict[str, Any]:
    """The error envelope of a failed call (stdout with ``--json``, else stderr)."""
    text = cli.out if cli.out.strip() else cli.err
    try:
        return json.loads(text)
    except ValueError:
        return {"unparsed_stdout": cli.out[:300], "unparsed_stderr": cli.err[:300]}


def assert_no_draft(cli: rt.Cli, run_id: str) -> None:
    """``show --draft`` of a run with no stored draft: exit 10 ``not_found`` naming the run."""
    assert cli.rc == 10, (cli.rc, cli.out, cli.err)
    error = envelope(cli)["error"]
    assert error["code"] == "not_found", error
    assert error["details"]["run_id"] == run_id, error


def state_of(live: rt.Live, run_id: str) -> dict[str, Any]:
    done = live.cli("show", "--no-refresh", "--json", run_id, timeout=120)
    return done.doc


# -- no model --------------------------------------------------------------------------------


def test_version_and_help_strings(live: rt.Live) -> None:
    done = live.cli("--version")
    note("version", {"rc": done.rc, "out": done.out.strip()})
    assert done.rc == 0 and done.out.startswith("review-run ")
    helped = live.cli("--help")
    assert helped.rc == 0 and "usage: review-run" in helped.out


def test_pr_forms_are_canonicalized_by_forgectl(live: rt.Live) -> None:
    owner = live.pr.split("/")[3]
    forms = {
        "url": live.pr,
        "url_upper_host": live.pr.replace("https://github.com", "https://GitHub.com"),
        "url_upper_owner": live.pr.replace(f"/{owner}/", f"/{owner.upper()}/"),
        "host_form": "github.com/" + live.pr.split("github.com/")[1].replace("/pull/", "#"),
    }
    seen: dict[str, Any] = {}
    for name, form in forms.items():
        done = live.cli("run", "--dry-run", "--json", form)
        pr = done.doc.get("pr") if done.rc == 0 else None
        seen[name] = {"rc": done.rc, "pr": None if pr is None else pr.replace(owner, "<owner>")}
    note("pr_forms", seen)
    assert all(v["rc"] == 0 for v in seen.values()), seen  # all four forms are accepted
    assert len({v["pr"] for v in seen.values()}) == 1, seen  # and name one canonical pr


def test_no_tmux_envelope_for_interactive_mode(live: rt.Live, tmp_path: Path) -> None:
    """PATH without any tmux: ``run --mode interactive`` ends exit 12 ``no_tmux`` with nothing allocated."""
    bin_dir = tmp_path / "notmux-bin"
    bin_dir.mkdir()
    for name in (
        "forgectl",
        "pr-comment",
        "agent-spawn",
        "claude-session",
        "wtctl",
        "termctl",
        "claude",
        "git",
        "gh",
    ):
        found = shutil.which(name)
        if found:
            (bin_dir / name).symlink_to(found)
    py = Path(os.path.realpath(shutil.which("python3") or "/usr/bin/python3"))
    (bin_dir / "python3").symlink_to(py)
    # A fallback must never reach the user's own tmux server: pin TMUX_TMPDIR and termctl's socket
    # to a private 0700 directory and drop TMUX.
    private_tmux = tmp_path / "t"
    private_tmux.mkdir(mode=0o700)
    private_tmux.chmod(0o700)
    env = {
        **live.env,
        "PATH": f"{bin_dir}:/usr/lib/no-such-dir",
        "TMUX_TMPDIR": str(private_tmux),
        "TERMCTL_SOCKET": str(private_tmux / "sock"),
    }
    env.pop("TMUX", None)
    proc = live.start(
        "run", "--json", "--mode", "interactive", "--model", rt.MODEL, live.pr, env=env
    )
    try:
        out, err = proc.communicate(timeout=300)
    finally:
        shutil.rmtree(private_tmux, ignore_errors=True)
    live.forget(proc)
    cli = rt.Cli(["run"], proc.pid, proc.returncode, out, err)
    doc = envelope(cli)
    note("no_tmux", {"rc": cli.rc, "envelope": doc})
    if cli.rc == 12 and doc.get("error", {}).get("reason") == "no_tmux":
        validate_against("cli/error.json", doc)
        assert doc["error"]["tool"] == "termctl"
        assert json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []
    else:
        pytest.fail(f"expected exit 12 no_tmux, got {cli.rc} {doc}")


def test_schema_newer_envelope(live: rt.Live) -> None:
    first = live.cli("list", "--json")  # creates the store
    assert first.rc == 0, first.err
    db = live.state_root / "state.db"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE schema_version SET version = 999 WHERE id = 1")
    try:
        results: dict[str, Any] = {}
        dry = live.cli("run", "--json", "--dry-run", live.pr)
        results["run_dry_run"] = {
            "rc": dry.rc,
            "would_exit": dry.doc.get("would_exit") if dry.rc == 0 else None,
        }
        for argv in (
            ("list", "--json"),
            ("run", "--json", "--model", rt.MODEL, live.pr),
            ("reconcile", "--json"),
            ("show", "--json", "rr-aaaaaaaa"),
        ):
            cli = live.cli(*argv)
            results[argv[0]] = {"rc": cli.rc, "envelope": envelope(cli)}
            assert cli.rc == 12, (argv, cli.rc, cli.out, cli.err)
            assert envelope(cli)["error"]["reason"] == "schema_newer"
            validate_against("cli/error.json", envelope(cli))
        ro = live.cli("list", "--read-only", "--json")
        results["list_read_only"] = {"rc": ro.rc, "envelope": envelope(ro)}
        assert ro.rc == 23, (ro.rc, ro.out, ro.err)
        ro_error = envelope(ro)["error"]
        assert ro_error["reason"] == "store_newer", ro_error
        assert ro_error["details"] == {"found": 999, "known": _known_version()}, ro_error
        note("schema_newer", results)
    finally:
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE schema_version SET version = ? WHERE id = 1", (_known_version(),))
    assert live.cli("list", "--json").rc == 0


def _known_version() -> int:
    from review_run.store_schema import MIGRATIONS

    return len(MIGRATIONS)


def test_cancel_of_a_run_whose_runner_was_killed_early(live: rt.Live) -> None:
    """SIGKILL of the runner as soon as the run exists (an agent may or may not exist yet: the
    observed ``agent_id`` is recorded): ``cancel`` ends it, a second ``cancel`` is a no-op."""
    proc = live.start("run", "--json", "--model", rt.MODEL, live.pr)
    run_id: str | None = None
    seen_agent: Any = "unset"
    end = time.monotonic() + 120
    while time.monotonic() < end and run_id is None:
        listed = live.cli("list", "--json", "--state", "running", timeout=60)
        for r in listed.doc.get("runs", []) if listed.rc == 0 else []:
            run_id, seen_agent = r["run_id"], r.get("agent_id")
        time.sleep(0.05)
    assert run_id is not None and rt.pid_is_review_run(proc.pid)
    proc.kill()  # the exact Popen pid
    proc.communicate(timeout=60)
    live.forget(proc)
    cli = live.cli("cancel", "--json", run_id, timeout=400)
    doc = envelope(cli)
    note(
        "cancel_runner_killed_early",
        {
            "rc": cli.rc,
            "agent_id_when_killed": seen_agent,
            "action": doc.get("action"),
            "changed": doc.get("changed"),
            "error": doc.get("error"),
        },
    )
    assert cli.rc in (0, 143), (cli.rc, cli.out, cli.err)
    final = state_of(live, run_id)
    note(
        "cancel_runner_killed_early_state",
        {k: final.get(k) for k in ("state", "reason", "exit_code", "teardown")},
    )
    assert final["state"] in ("failed", "done")
    again = live.cli("cancel", "--json", run_id, timeout=180)
    note(
        "cancel_terminal",
        {
            "rc": again.rc,
            "action": envelope(again).get("action"),
            "changed": envelope(again).get("changed"),
        },
    )
    assert again.rc == 0 and envelope(again)["changed"] is False
    unknown = live.cli("cancel", "--json", "rr-zzzzzzzz", timeout=60)
    note("cancel_unknown", {"rc": unknown.rc, "doc": envelope(unknown)})
    assert unknown.rc == 10
    nodraft = live.cli("show", "--draft", "--json", run_id)
    note("show_draft_without_draft", {"rc": nodraft.rc, "doc": envelope(nodraft)})
    assert_no_draft(nodraft, run_id)
    live.record_costs("env_killed_early")


# -- billed: an escalated run (two runs, haiku, a few cents) ----------------------------------

ESC: dict[str, Any] = {}


def test_escalated_run_then_plugin_changed_on_resume_and_cancel_of_it(live: rt.Live) -> None:
    plugin = make_plugin(live, "live-extra", "extra-review", "A second plugin, only hashed here.")
    guidelines = write_private(live.root / "env-needs-input.md", NEEDS_INPUT_GUIDELINES)
    config = write_private(
        live.root / "env.yaml", f"guidelines_file: {guidelines}\nplugin_dirs:\n  - {plugin}\n"
    )
    first = live.run(
        "--config",
        str(config),
        "--skill",
        "live-extra:extra-review",
        "--label",
        "b=2",
        "--label",
        "a=1",
        "--label",
        "a=1",
    )
    assert first.rc == 13, (first.rc, first.out, first.err)
    doc = first.doc
    validate_against("cli/run.json", doc)
    live.record_costs("env_escalated")
    note(
        "escalated_run",
        {
            k: doc.get(k)
            for k in ("state", "reason", "exit_code", "phase", "labels", "mode", "agent_id")
        },
    )
    ESC.update(run_id=doc["run_id"], config=str(config), plugin=str(plugin))

    shown = live.cli("show", "--json", doc["run_id"])  # a refreshing show of an escalated run
    note(
        "show_escalated",
        {"rc": shown.rc, "state": shown.doc.get("state"), "reason": shown.doc.get("reason")},
    )
    assert (
        shown.rc == 0 and shown.doc["state"] == "escalated"
    )  # show prints the run; 13 is only for run/resume
    nodraft = live.cli("show", "--draft", "--json", doc["run_id"])
    note("show_draft_escalated", {"rc": nodraft.rc, "doc": envelope(nodraft)})
    assert_no_draft(nodraft, doc["run_id"])
    assert doc["labels"] == ["b=2", "a=1", "a=1"], doc["labels"]

    skill = plugin / "skills" / "extra-review" / "SKILL.md"
    skill.chmod(0o644)
    skill.write_text(skill.read_text() + "\nchanged after the launch\n")
    answer = write_private(live.root / "env-answer.txt", "The codeword is HERON7.\n")
    resumed = live.cli("resume", "--json", "--prompt-file", str(answer), doc["run_id"])
    env = envelope(resumed)
    note("plugin_changed", {"rc": resumed.rc, "envelope": env})
    assert resumed.rc == 12 and env["error"]["reason"] == "plugin_changed"
    validate_against("cli/error.json", env)
    after = state_of(live, doc["run_id"])
    assert (after["state"], after["reason"]) == ("escalated", "needs_input")  # unchanged


def test_cancel_of_an_escalated_run(live: rt.Live) -> None:
    if "run_id" not in ESC:
        pytest.skip("no escalated run")
    cli = live.cli("cancel", "--json", ESC["run_id"], timeout=400)
    note("cancel_escalated", {"rc": cli.rc, "doc": envelope(cli)})
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    assert (envelope(cli)["action"], envelope(cli)["changed"]) == ("none", True), envelope(cli)
    final = state_of(live, ESC["run_id"])
    note(
        "cancel_escalated_state",
        {k: final.get(k) for k in ("state", "reason", "exit_code", "teardown")},
    )
    assert final["state"] == "failed" and final["reason"] == "canceled"
    assert json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []
    live.record_costs("env_escalated")


# -- billed: no-wait object, cancel of a live agent, signals ----------------------------------


def wait_for_agent(live: rt.Live, run_id: str, seconds: float = 120.0) -> dict[str, Any]:
    end = time.monotonic() + seconds
    doc: dict[str, Any] = {}
    while time.monotonic() < end:
        doc = state_of(live, run_id)
        if doc.get("agent_id"):
            return doc
        time.sleep(0.5)
    return doc


def test_no_wait_object_and_cancel_of_a_live_agent(live: rt.Live) -> None:
    cli = live.run("--no-wait", "--label", "z=1", "--label", "a=1", "--label", "a=1")
    assert cli.rc == 0, (cli.rc, cli.out, cli.err)
    doc = cli.doc
    validate_against("cli/run.json", doc)
    keys = (
        "run_id",
        "state",
        "phase",
        "exit_code",
        "agent_id",
        "csession_id",
        "head_sha",
        "anchor",
        "labels",
        "pr",
        "repo",
        "mode",
        "skill",
    )
    note("no_wait_object", {k: doc.get(k) for k in keys})
    assert doc["state"] == "running" and doc["agent_id"]
    assert doc["labels"] == ["z=1", "a=1", "a=1"], doc["labels"]  # given order, duplicates kept
    nodraft = live.cli("show", "--draft", "--json", doc["run_id"])
    note("show_draft_running", {"rc": nodraft.rc, "doc": envelope(nodraft)})
    assert_no_draft(nodraft, doc["run_id"])
    cancel = live.cli("cancel", "--json", doc["run_id"], timeout=400)
    note("cancel_live_agent", {"rc": cancel.rc, "doc": envelope(cancel)})
    assert cancel.rc == 0, (cancel.rc, cancel.out, cancel.err)
    assert (envelope(cancel)["action"], envelope(cancel)["changed"]) == ("stop", True)
    final = state_of(live, doc["run_id"])
    assert (final["state"], final["reason"]) == ("failed", "canceled")
    assert json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []
    live.record_costs("env_nowait_cancel")


@pytest.mark.parametrize(
    ("sig", "expected"), [(signal.SIGTERM, 143), (signal.SIGINT, 130), (signal.SIGHUP, 130)]
)
def test_signal_during_a_blocking_run(live: rt.Live, sig: signal.Signals, expected: int) -> None:
    proc = live.start("run", "--json", "--model", rt.MODEL, live.pr)
    run_id: str | None = None
    end = time.monotonic() + 120
    while time.monotonic() < end and run_id is None:
        listed = live.cli("list", "--json", "--state", "running", timeout=60)
        runs = listed.doc.get("runs", []) if listed.rc == 0 else []
        for r in runs:
            if r.get("agent_id"):  # signal only once the agent id is stored
                run_id = r["run_id"]
        time.sleep(0.5)
    assert run_id is not None, "the run never stored an agent id"
    assert rt.pid_is_review_run(proc.pid)
    proc.send_signal(sig)  # the exact Popen pid, just verified
    out, err = proc.communicate(timeout=300)
    live.forget(proc)
    final = state_of(live, run_id)
    note(
        f"signal_{sig.name}",
        {
            "rc": proc.returncode,
            "stdout_bytes": len(out),
            "state": final.get("state"),
            "reason": final.get("reason"),
            "exit_code": final.get("exit_code"),
            "cancel_requested": final.get("cancel_requested_at") is not None,
        },
    )
    assert proc.returncode == expected, (proc.returncode, out, err)
    agents = json.loads(live.tool("agent-spawn", "list", "--json").stdout)["agents"]
    note(f"signal_{sig.name}_agents_left", len(agents))
    if sig is not signal.SIGHUP:
        assert (final["state"], final["reason"]) == ("failed", "canceled")
        assert agents == []
    else:  # SIGHUP only stops waiting: the run is finished by show/wait/reconcile
        assert out == "", out
        assert final["state"] == "running", final
        assert final.get("cancel_requested_at") is None, final
        assert len(agents) == 1, agents
        waited = live.cli("wait", "--json", run_id, timeout=600)
        note(
            "signal_SIGHUP_then_wait",
            {
                "rc": waited.rc,
                "state": waited.doc.get("state"),
                "reason": waited.doc.get("reason"),
                "exit_code": waited.doc.get("exit_code"),
                "failure": waited.doc.get("failure"),
                "envelope": envelope(waited) if waited.rc != 0 else None,
            },
        )
        # SIGHUP in the late window (agent id stored): the run stays running, no cancellation,
        # 1 live agent; the later wait ends done. Launcher in flight (observed live): launch.json is
        # the interrupted envelope; recovery gives runner_lost, or done/killed when a session was
        # already started; never launch_failed with a live agent. #138's live-agent half was not
        # reproduced live.
        ended = state_of(live, run_id)
        assert ended["state"] in ("done", "failed"), ended
        assert ended.get("teardown") == "done", ended
    live.record_costs(f"env_signal_{sig.name}")
