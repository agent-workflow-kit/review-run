"""Live cases of issue #42 that need no model: real wtctl, real pr-comment, real forgectl, real
processes on a private state root (group A of the remaining live work).

Marker ``live`` only (``tests/live/conftest.py``). Same fixture and isolation as the headless
suite: ``REVIEW_RUN_LIVE_PR`` (the throwaway fixture pull request), a private HOME per suite, a
copy of the ``gh`` login. Nothing is billed and nothing is posted. Observed results:
docs/live-tests.md, "Cases that need no model".

Never touched here: the real crontab (``cron install|uninstall|--dry-run`` read it, and the
2026-11-28 incident wrote to it: no ``crontab`` is ever run by this file).
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from review_run import throwaway
from tests.conftest import validate_against
from tests.live import rt_harness as rt

REPO = rt.REPO


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[rt.Live]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    env = rt.make_live(tmp_path_factory.mktemp("rr-live-nm"))
    try:
        yield env
    finally:
        rt.shutdown(env)


@pytest.fixture
def lenv(live: rt.Live, monkeypatch: pytest.MonkeyPatch) -> rt.Live:
    """The product's in-process gateway runs the real siblings with the private environment."""
    for name in (
        "PATH",
        "HOME",
        "GH_CONFIG_DIR",
        "LANG",
        *(k for k in live.env if k.startswith("XDG_")),
    ):
        monkeypatch.setenv(name, live.env[name])
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    return live


@pytest.fixture(scope="module")
def head(live: rt.Live) -> tuple[str, str]:
    """``(repo id, head sha)`` of the fixture pull request, from the real forgectl."""
    done = live.tool("forgectl", "show", live.pr, "--json")
    assert done.returncode == 0, done.stderr
    doc = json.loads(done.stdout)
    return doc["repo"], doc["head"]["sha"]


# -- wtctl (the 13 items of the PR #94 note) -----------------------------------------------------


def wt(live: rt.Live, *argv: str) -> tuple[int, dict[str, Any]]:
    done = live.tool("wtctl", *argv, "--json")
    out = done.stdout.decode()
    return done.returncode, (json.loads(out) if out.strip() else {})


def test_wtctl_throwaway_lifecycle_matches_what_the_code_run_assumes(
    lenv: rt.Live, head: tuple[str, str]
) -> None:
    repo, sha = head
    run_id = "rr-nomodel1"
    made = throwaway.create(
        repo, sha, run_id, "auto:live-test", ["d1"]
    )  # real wtctl, product checks
    try:
        assert made.path.endswith("/" + made.id)  # item 1: path == base_dir/id, checked by create()
        info = os.lstat(made.path)
        assert info.st_mode & 0o777 == 0o700 and info.st_uid == os.geteuid()  # item 2
        assert os.path.realpath(made.path) == made.path
        assert (Path(made.path) / "mathutil.py").is_file()  # a real checkout of the pinned ref
        assert throwaway.find_ours(run_id) == [made.id]  # item 5: both labels match exactly
        assert throwaway.find_ours("rr-other") == []  # another run's label does not match
        rc, listed = wt(lenv, "list", "--throwaways", "--label", "owner=review-run")
        assert rc == 0 and made.id in {r["id"] for r in listed["records"]}
        rc, doc = wt(lenv, "list", "--throwaways", "--label", "run=nonexistent")
        assert rc == 0 and doc["records"] == []
        # item 12: --decision-id accepted with whatever id the run recorded; item 13 below
        assert throwaway.remove(made.id, "auto:live-test", ["d1", "d2"]) is True
        assert not Path(made.path).exists()
        # item 3: a removed record is not listed by default; item 6/13: a second remove is exit 10
        assert throwaway.find_ours(run_id) == []
        rc, again = wt(lenv, "remove", made.id, "--actor", "auto:live-test")
        assert rc == 10, (rc, again)
        assert throwaway.remove(made.id, "auto:live-test", []) is True  # exit 10 counts as gone
    finally:
        throwaway.remove_all_ours(run_id, "auto:live-test", [])


def test_two_simultaneous_creates_on_one_repo_are_safe(
    lenv: rt.Live, head: tuple[str, str]
) -> None:
    """Item 10: concurrent ``create --throwaway`` calls with different run labels."""
    repo, sha = head
    results: dict[str, Any] = {}

    def one(run_id: str) -> None:
        try:
            results[run_id] = throwaway.create(repo, sha, run_id, "auto:live-test", [])
        except BaseException as exc:  # noqa: BLE001 - recorded, asserted below
            results[run_id] = exc

    ids = ["rr-nomodelc1", "rr-nomodelc2", "rr-nomodelc3"]
    threads = [threading.Thread(target=one, args=(i,)) for i in ids]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=300)
        assert all(isinstance(results.get(i), throwaway.Throwaway) for i in ids), results
        assert len({results[i].id for i in ids}) == 3 and len({results[i].path for i in ids}) == 3
        for i in ids:
            assert throwaway.find_ours(i) == [results[i].id]  # each run sees only its own
    finally:
        for i in ids:
            throwaway.remove_all_ours(i, "auto:live-test", [])
    assert all(
        not Path(r.path).exists() for r in results.values() if isinstance(r, throwaway.Throwaway)
    )


def test_an_unknown_ref_leaves_nothing_behind(lenv: rt.Live, head: tuple[str, str]) -> None:
    """Item 11, the local half: a ref that does not exist (the fork-head case is a ref no fetch can
    find) ends as ``ref_unavailable`` and leaves no record."""
    repo, _ = head
    run_id = "rr-nomodelnr"
    with pytest.raises(throwaway.CreateSkip) as caught:
        throwaway.create(repo, "0" * 40, run_id, "auto:live-test", [])
    print("unknown ref ->", caught.value.reason, "orphan_possible:", caught.value.orphan_possible)
    assert caught.value.reason == "ref_unavailable"
    assert caught.value.orphan_possible is False
    assert throwaway.find_ours(run_id) == []
    rc, doc = wt(lenv, "list", "--throwaways", "--label", f"run={run_id}", "--all")
    assert rc == 0 and doc["records"] == []


def test_a_killed_create_leaves_a_record_the_product_can_find_and_remove(
    lenv: rt.Live, head: tuple[str, str]
) -> None:
    """Items 7 to 9: a ``wtctl create`` killed mid-flight (its exact pid) may leave a ``creating``
    or ``partial`` record. Whatever it leaves, ``remove_all_ours`` ends with nothing listed."""
    repo, sha = head
    run_id = "rr-nomodelkc"
    argv = [*throwaway.create_argv(repo, sha, run_id, "auto:live-test", [])]
    proc = subprocess.Popen(  # noqa: S603
        ["wtctl", *argv], env=lenv.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    time.sleep(0.4)
    killed = proc.poll() is None
    if killed:
        proc.kill()  # the exact Popen pid
    proc.communicate(timeout=60)
    after: dict[str, Any] = {"records": []}
    try:
        if not killed:
            pytest.skip("wtctl create had already finished before the kill")
        rc, doc = wt(lenv, "list", "--throwaways", "--label", f"run={run_id}", "--all")
        states = [r.get("state") for r in doc.get("records", [])]
        print("after kill records:", states)
        if rc == 0 and not states:
            pytest.skip("the kill landed before wtctl wrote any record")
        assert rc == 0 and states and set(states) <= {"creating", "partial"}, (rc, doc)
        ours = throwaway.find_ours(run_id)
        assert ours, "the product's own lookup does not see the creating record"
        left_ok, left = throwaway.remove_all_ours(run_id, "auto:live-test", [])
        print("remove_all_ours ->", left_ok, left)
        # a creating record cannot be removed by the product (reported as not gone, naming the id);
        # a partial one may be removable, so only a failed removal is required to name our record
        if not left_ok:
            assert left in ours, (left_ok, left, ours)
        rc3, settled = wt(lenv, "reconcile", "--yes")  # wtctl's own settlement, private state only
        print("wtctl reconcile ->", rc3, sorted(settled))
        assert rc3 == 0, (rc3, settled)
    finally:
        rc2, after = wt(lenv, "list", "--throwaways", "--label", f"run={run_id}")
        assert rc2 == 0
        if not killed:
            throwaway.remove_all_ours(run_id, "auto:live-test", [])
    assert after["records"] == [], after  # the final list is empty after the reconcile


# -- pr-comment draft sizes ----------------------------------------------------------------------

LIMIT = 16 * 1024 * 1024


def draft_bytes(total: int) -> bytes:
    """A valid draft of exactly ``total`` bytes (compact, sorted keys, ASCII): file-level findings
    whose bodies carry the size."""
    findings: list[dict[str, Any]] = []

    def encode() -> bytes:
        doc = {
            "schema_version": 1,
            "draft_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "pr": "github.com/o/r#1",
            "anchor": {
                "head_sha": "a" * 40,
                "base_ref": "main",
                "base_sha": None,
                "merge_base_sha": None,
            },
            "event": "comment",
            "body": "b",
            "findings": findings,
        }
        return json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()

    n = 0
    while len(encode()) < total - 70000:
        findings.append(
            {
                "id": f"f{n}",
                "path": "a.py",
                "line": None,
                "severity": "info",
                "title": "t",
                "body": "x" * 65536,
            }
        )
        n += 1
    findings.append(
        {"id": f"f{n}", "path": "a.py", "line": None, "severity": "info", "title": "t", "body": ""}
    )
    gap = total - len(encode())
    assert 0 <= gap <= 65536, gap
    findings[-1]["body"] = "x" * gap
    data = encode()
    assert len(data) == total
    return data


@pytest.mark.parametrize(
    ("label", "total", "valid"),
    [
        ("8 MiB", 8 * 1024 * 1024, True),
        ("one byte under 16 MiB", LIMIT - 1, True),
        ("exactly 16 MiB", LIMIT, True),
        ("one byte over 16 MiB", LIMIT + 1, False),
    ],
)
def test_real_draft_check_at_the_size_bounds(
    live: rt.Live, label: str, total: int, valid: bool
) -> None:
    done = live.tool("pr-comment", "draft", "check", "-", "--json", stdin=draft_bytes(total))
    out = json.loads(done.stdout)
    print(label, "->", done.returncode, out["valid"], out["errors"][:1])
    assert (done.returncode, out["valid"]) == ((0, True) if valid else (2, False))
    if not valid:
        assert out["errors"] == [
            {"pointer": "", "message": "draft is larger than 16 MiB", "kind": None}
        ]


def test_body_at_the_64_kib_edge(live: rt.Live) -> None:
    for size, valid in ((65536, True), (65537, False)):
        doc = json.loads(draft_bytes(1000))
        doc["body"] = "y" * size
        done = live.tool(
            "pr-comment", "draft", "check", "-", "--json", stdin=json.dumps(doc).encode()
        )
        assert (done.returncode == 0) is valid, (size, done.stdout[:200])
        if not valid:
            out = json.loads(done.stdout)
            assert done.returncode == 2, (size, done.returncode)
            assert out["errors"][0]["pointer"] == "/body", out["errors"]


# -- leases between real processes ---------------------------------------------------------------

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from review_run.store import Store
    with Store.open(Path(sys.argv[1])) as s:
        lease = s.acquire_lease("reconcile")
        print("held" if lease else "refused", flush=True)
        time.sleep(600)
    """
)


def start_holder(live: rt.Live) -> subprocess.Popen[str]:
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HOLDER, str(live.state_root)],
        env={**live.env, "PYTHONPATH": str(REPO / "src")},
        stdout=subprocess.PIPE,
        text=True,
    )
    live.pids.append(proc.pid)
    assert proc.stdout is not None
    line: list[str] = []
    reader = threading.Thread(target=lambda: line.append(proc.stdout.readline()), daemon=True)  # type: ignore[union-attr]
    reader.start()
    reader.join(timeout=60)
    if not line or line[0].strip() != "held":  # bounded: end exactly this holder, then fail
        proc.kill()
        proc.wait(timeout=30)
        live.forget(proc)
        raise AssertionError(f"the lease holder did not report 'held' within 60 s: {line!r}")
    return proc


def reconcile_doc(live: rt.Live) -> dict[str, Any]:
    done = live.cli("reconcile", "--json", timeout=120)
    assert done.rc == 0, (done.rc, done.out, done.err)
    return done.doc


def test_a_live_holder_keeps_the_lease_a_stalled_one_too_and_a_dead_one_loses_it(
    live: rt.Live,
) -> None:
    assert reconcile_doc(live)["already_running"] is False  # creates the store; nothing held
    holder = start_holder(live)
    try:
        assert reconcile_doc(live)["already_running"] is True  # a live holder in another process
        holder.send_signal(
            signal.SIGSTOP
        )  # a stalled holder: alive, not renewing (the pid just started)
        time.sleep(1)
        assert reconcile_doc(live)["already_running"] is True  # until the TTL (300 s) it is kept
        holder.send_signal(signal.SIGCONT)
        holder.kill()  # the exact Popen pid
        holder.wait(timeout=30)
        doc = reconcile_doc(live)  # PID and start time are verifiably gone: taken over at once
        assert doc["already_running"] is False
    finally:
        if holder.poll() is None:
            holder.send_signal(signal.SIGCONT)
            holder.kill()
            holder.wait(timeout=30)
        live.forget(holder)


def test_many_simultaneous_reconciles_run_one_pass_at_a_time(live: rt.Live) -> None:
    procs = [live.start("reconcile", "--json") for _ in range(8)]
    outs = [p.communicate(timeout=180) for p in procs]
    for p in procs:
        live.forget(p)
    codes = [p.returncode for p in procs]
    assert codes == [0] * 8, (codes, [o[1] for o in outs])
    docs = [json.loads(o[0]) for o in outs]
    assert any(d["already_running"] is False for d in docs)  # somebody always ran
    with sqlite3.connect(f"file:{live.state_root / 'state.db'}?mode=ro", uri=True) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT COUNT(*) FROM leases WHERE name='reconcile'").fetchone() == (
            0,
        )  # released


# -- the state root of a dry run and of an unusable run ------------------------------------------


def test_the_environment_of_this_suite_is_private(tmp_path: Path) -> None:
    """A fresh ``make_live`` points HOME and every XDG directory under its own tree, not the real home."""
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    mine = rt.make_live(tmp_path / "priv")
    try:
        real = rt.real_home().resolve()
        for name in (
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "XDG_DATA_HOME",
            "XDG_CACHE_HOME",
        ):
            path = Path(mine.env[name]).resolve()
            assert path.is_relative_to(mine.root.resolve()), (name, path)
            assert not path.is_relative_to(real), (name, path)
        assert mine.state_root.resolve().is_relative_to(mine.root.resolve())
    finally:
        rt.wipe_root(mine.root)


def test_real_forgectl_show_of_the_fixture_validates(live: rt.Live) -> None:
    done = live.cli("run", "--dry-run", "--json", live.pr)
    assert done.rc == 0, done.err
    validate_against("cli/run-dry-run.json", done.doc)
