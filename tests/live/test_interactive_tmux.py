"""Interactive mode on a real terminal: ``run --mode interactive`` against the real agent-spawn,
termctl, claude-session and Claude Code in a private tmux server (issue #39 note on #42).

An agent plays the human with ``send-keys``. Marker ``live`` only. The two ``dialog`` cases cost
nothing (Claude Code never reaches the model); the other two use haiku (a few cents each).

Isolation: the tmux server is private. ``TMUX_TMPDIR`` is a fresh 0700 directory and
``TERMCTL_SOCKET`` an absolute socket path inside it, so neither agent-spawn nor termctl can reach
the user's own tmux server (an unset or invalid ``TMUX_TMPDIR`` would silently select
``/tmp/tmux-<uid>/default``): the first test refuses to go on unless termctl's own dry run names
the private socket. The server is ended with ``kill-server`` on that socket only.
Observed results: docs/live-tests.md, "Interactive mode in tmux".
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import rt_harness as rt
from tests.live.tmux_driver import Tmux, tmux_path

OBSERVED: dict[str, Any] = {}


def note(key: str, value: Any) -> None:
    OBSERVED[key] = value
    print(f"OBSERVED {key}: {json.dumps(value, sort_keys=True)}")


pytestmark = pytest.mark.skipif(tmux_path() is None, reason="tmux is not on PATH")


class World:
    def __init__(self, live: rt.Live, tmux: Tmux, tmux_dir: Path) -> None:
        self.live, self.tmux, self.tmux_dir = live, tmux, tmux_dir


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    if shutil.which("termctl") is None:
        pytest.skip("termctl is not on PATH (install it into the live tools directory)")
    live = rt.make_live(tmp_path_factory.mktemp("rr-live-ia"))
    tmux_dir = Path(
        tempfile.mkdtemp(prefix="rrt")
    )  # short: a unix socket path is at most ~100 bytes
    tmux_dir.chmod(0o700)
    socket = tmux_dir / f"tmux-{os.getuid()}" / "default"
    live.env["TMUX_TMPDIR"] = str(tmux_dir)
    live.env["TERMCTL_SOCKET"] = str(socket)
    live.env.pop("TMUX", None)
    tmux = Tmux(tmux_dir, dict(live.env))
    tmux.tmpdir = tmux_dir
    tmux.env["TMUX_TMPDIR"] = str(tmux_dir)
    tmux.socket = "default"
    try:
        probe = subprocess.run(  # noqa: S603 - a dry run: nothing is started
            ["termctl", "--json", "open", "--dry-run", "--name", "probe", "--", "sleep", "1"],
            env=live.env, capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        assert probe.returncode == 0, probe.stdout + probe.stderr
        assert json.loads(probe.stdout)["socket_path"] == str(socket), (
            "termctl would use another tmux server"
        )
        yield World(live, tmux, tmux_dir)
    finally:
        try:
            tmux.started = True
            tmux.close()
        finally:
            try:
                rt.shutdown(live)
            finally:
                shutil.rmtree(tmux_dir, ignore_errors=True)


def windows(w: World) -> list[str]:
    out = w.tmux.tmux("list-windows", "-a", "-F", "#{session_name}:#{window_index}", check=False)
    return [line for line in out.split("\n") if line]


def answer_dialogs(w: World, target: str, stop_at: str | None = None) -> list[str]:
    """Play the human through Claude Code's first-run dialogs (theme, security note, folder trust)
    in window ``target``; return the dialogs answered. Stops when ``stop_at`` is on the screen
    (before answering it) or when no dialog is left."""
    answered: list[str] = []
    quiet_since = time.monotonic()
    end = time.monotonic() + 120
    while time.monotonic() < end:
        screen = w.tmux.capture(target)
        if stop_at is not None and stop_at in screen:
            return answered
        if "Choose the text style" in screen:
            w.tmux.send("Enter", name=target)
            answered.append("theme")
        elif "Press Enter to continue" in screen:
            w.tmux.send("Enter", name=target)
            answered.append("security_note")
        elif "Yes, I trust this folder" in screen:
            w.tmux.send("Down", name=target)
            time.sleep(0.3)
            w.tmux.send("Enter", name=target)
            answered.append("trust_folder")
        elif "Enter to confirm" in screen and "❯ No, exit" in screen and "Yes, " in screen:
            w.tmux.send(
                "Down", name=target
            )  # any other "No, exit / Yes, ..." dialog (plugin or settings approval)
            time.sleep(0.3)
            w.tmux.send("Enter", name=target)
            answered.append(
                "approve_"
                + next(
                    ln.strip().split(",")[1].strip()[:20]
                    for ln in screen.split("\n")
                    if "Yes," in ln
                )
            )
        else:
            if answered and time.monotonic() - quiet_since > 6:
                return answered
            time.sleep(0.5)
            continue
        quiet_since = time.monotonic()
        time.sleep(1.5)
    return answered


def wait_window(w: World, proc: Any, seconds: float = 90.0) -> str:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = windows(w)
        if found:
            return found[0]
        assert proc.poll() is None, f"the run ended before a window opened: {proc.communicate()}"
        time.sleep(0.5)
    raise AssertionError("no window opened")


def finish(w: World, proc: Any, seconds: float = 300.0) -> dict[str, Any]:
    out, err = proc.communicate(timeout=seconds)
    try:
        doc = json.loads(out)
    except ValueError:
        doc = {"unparsed": out[:300], "stderr": err[:300]}
    return {"rc": proc.returncode, "doc": doc}


def run_fields(doc: dict[str, Any]) -> dict[str, Any]:
    keys = ("state", "reason", "exit_code", "mode", "phase", "warnings", "teardown", "agent_id")
    return {k: doc.get(k) for k in keys}


def agent_view(w: World, agent_id: str | None) -> dict[str, Any]:
    if not agent_id:
        return {}
    done = w.live.tool("agent-spawn", "show", "--json", agent_id)
    try:
        doc = json.loads(done.stdout)
    except ValueError:
        return {"rc": done.returncode}
    agent = doc.get("agent", doc)
    return {
        k: agent.get(k) for k in ("status", "needs_attention", "park_reason", "mode", "placement")
    }


def test_window_closed_at_the_trust_dialog_ends_killed_exit_15(world: World) -> None:
    proc = world.live.start(
        "run", "--json", "--mode", "interactive", "--model", rt.MODEL, world.live.pr
    )
    target = wait_window(world, proc)
    answer_dialogs(
        world, target, stop_at="Yes, I trust this folder"
    )  # theme and security note only
    note(
        "window_screen_before_close",
        {"has_trust_dialog": "trust this folder" in world.tmux.capture(target)},
    )
    world.tmux.tmux("kill-window", "-t", target)
    result = finish(world, proc)
    doc = result["doc"]
    note(
        "window_close",
        {"rc": result["rc"], **run_fields(doc), "agent": agent_view(world, doc.get("agent_id"))},
    )
    assert result["rc"] == 15, result
    assert (doc["state"], doc["reason"], doc["mode"]) == ("failed", "killed", "interactive")
    assert json.loads(world.live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []


def test_user_quits_at_the_trust_dialog_ends_unreported_exit_14(world: World) -> None:
    proc = world.live.start(
        "run", "--json", "--mode", "interactive", "--model", rt.MODEL, world.live.pr
    )
    target = wait_window(world, proc)
    answer_dialogs(world, target, stop_at="Yes, I trust this folder")
    world.tmux.wait_for("Yes, I trust this folder", name=target)
    world.tmux.send(
        "Enter", name=target
    )  # the default choice is "No, exit": claude quits, no report
    result = finish(world, proc)
    doc = result["doc"]
    note(
        "user_quit",
        {"rc": result["rc"], **run_fields(doc), "agent": agent_view(world, doc.get("agent_id"))},
    )
    assert result["rc"] == 14, result
    assert (doc["state"], doc["reason"]) == ("failed", "unreported")
    assert json.loads(world.live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []


def start_review(world: World) -> tuple[Any, str]:
    proc = world.live.start(
        "run", "--json", "--mode", "interactive", "--model", rt.MODEL, world.live.pr
    )
    target = wait_window(world, proc)
    answered = answer_dialogs(world, target)
    note("dialogs_answered", answered)
    return proc, target


def watch_until(
    world: World, proc: Any, target: str, seconds: float, stop: Callable[[str], bool]
) -> str:
    end = time.monotonic() + seconds
    screen = ""
    while time.monotonic() < end and proc.poll() is None:
        found = windows(world)
        if target not in found:
            return screen
        screen = world.tmux.capture(target)
        if stop(screen):
            return screen
        time.sleep(1)
    return screen


def test_window_closed_while_the_session_works_ends_killed_exit_15(world: World) -> None:
    proc, target = start_review(world)
    screen = watch_until(
        world, proc, target, 180, lambda s: "esc to interrupt" in s or "Skill(" in s or "Read(" in s
    )
    note("mid_run_screen_tail", [line for line in screen.split("\n") if line.strip()][-6:])
    if proc.poll() is not None:
        pytest.skip("the run ended before the window could be closed mid-work")
    world.tmux.tmux("kill-window", "-t", target)
    result = finish(world, proc)
    doc = result["doc"]
    note(
        "window_close_mid_run",
        {"rc": result["rc"], **run_fields(doc), "agent": agent_view(world, doc.get("agent_id"))},
    )
    world.live.record_costs("interactive_close")
    assert result["rc"] == 15, result
    assert (doc["state"], doc["reason"]) == ("failed", "killed")
    assert json.loads(world.live.tool("agent-spawn", "list", "--json").stdout)["agents"] == []


def test_a_full_interactive_review_to_the_end(world: World) -> None:
    proc, target = start_review(world)
    started = time.monotonic()
    last_screen = ""
    answered_more: list[str] = []
    end = started + 420
    while time.monotonic() < end and proc.poll() is None:
        found = windows(world)
        if target in found:
            last_screen = world.tmux.capture(target)
            if "Do you want to proceed" in last_screen or "Allow this" in last_screen:
                world.tmux.send("Enter", name=target)  # a permission prompt: allow once
                answered_more.append("permission_prompt")
        time.sleep(2)
    elapsed = round(time.monotonic() - started)
    if proc.poll() is None:  # stuck: record what the screen shows, then close the window
        note("stuck_screen_tail", [line for line in last_screen.split("\n") if line.strip()][-12:])
        world.tmux.tmux("kill-window", "-t", target)
    result = finish(world, proc)
    doc = result["doc"]
    note(
        "interactive_full",
        {
            "rc": result["rc"],
            "seconds": elapsed,
            "extra_answers": answered_more,
            **run_fields(doc),
            "agent": agent_view(world, doc.get("agent_id")),
            "window_left": windows(world),
        },
    )
    world.live.record_costs("interactive_full")
    assert result["rc"] in (0, 13, 14, 15), result  # recorded, not promised: see docs/live-tests.md
    if result["rc"] == 0:
        assert doc["state"] == "done" and "skill_unchecked" in doc["warnings"]
