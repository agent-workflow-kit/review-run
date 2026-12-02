"""Unit tests of the helpers of the live round-trip harness (no network, no billed run)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.live import rt_harness as rt

NOW = 1_800_000_000.0


def login(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "login.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_login_far_from_expiry_does_not_skip(tmp_path: Path) -> None:
    path = login(tmp_path, {"claudeAiOauth": {"expiresAt": int((NOW + 7200) * 1000)}})
    assert rt.login_expiry_reason(path, NOW) is None


@pytest.mark.parametrize("offset", [-10, 60, 1700])
def test_login_expired_or_expiring_within_30_minutes_skips(tmp_path: Path, offset: int) -> None:
    path = login(tmp_path, {"claudeAiOauth": {"expiresAt": int((NOW + offset) * 1000)}})
    assert "30 minutes" in (rt.login_expiry_reason(path, NOW) or "")


@pytest.mark.parametrize("payload", [{}, {"claudeAiOauth": {}}, {"claudeAiOauth": []}, []])
def test_login_without_the_field_does_not_skip(tmp_path: Path, payload: object) -> None:
    assert rt.login_expiry_reason(login(tmp_path, payload), NOW) is None


def test_login_reason_never_echoes_the_file(tmp_path: Path) -> None:
    path = login(tmp_path, {"claudeAiOauth": {"expiresAt": 1, "accessToken": "SECRET-TOKEN"}})
    assert "SECRET-TOKEN" not in (rt.login_expiry_reason(path, NOW) or "")


def test_wipe_root_removes_credentials_and_read_only_trees(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    (root / "gh").mkdir(parents=True)
    (root / "home" / ".claude").mkdir(parents=True)
    (root / "gh" / "hosts.yml").write_text("x")
    (root / "home" / ".claude" / ".credentials.json").write_text("x")
    (root / "locked").mkdir()
    (root / "locked" / "f").write_text("x")
    (root / "locked").chmod(0o500)
    rt.wipe_root(root)
    assert not root.exists()


def test_make_live_wipes_the_tree_when_a_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hosts = tmp_path / "hosts.yml"
    hosts.write_text("x")
    monkeypatch.setattr(rt, "gh_hosts", lambda: hosts)
    monkeypatch.setattr(rt, "claude_login", lambda: tmp_path / "missing.json")
    root = tmp_path / "rr"
    root.mkdir()
    with pytest.raises(FileNotFoundError):
        rt.make_live(root)
    assert not root.exists()


def test_a_pid_that_is_not_review_run_is_not_ours() -> None:
    assert rt.pid_is_review_run(1) is False
    assert rt.pid_is_review_run(2**22 + 1) is False


def fake_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing: bytes
) -> tuple[rt.Live, list[str]]:
    live = rt.Live(tmp_path, "pr", {})
    stopped: list[str] = []

    def tool(*argv: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        if argv[1] == "list":
            return subprocess.CompletedProcess(list(argv), 0, listing, b"")
        stopped.append(argv[-1])
        return subprocess.CompletedProcess(list(argv), 0, b"{}", b"")

    monkeypatch.setattr(live, "tool", tool)
    return live, stopped


def test_stop_leftovers_stops_launching_and_live_agents_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = [
        {"agent_id": "a1", "status": "live"},
        {"agent_id": "a2", "status": "launching"},
        {"agent_id": "a3", "status": "torn_down"},
        {"agent_id": "a4", "status": "parked"},
    ]
    live, stopped = fake_live(tmp_path, monkeypatch, json.dumps({"agents": agents}).encode())
    assert rt.stop_leftovers(live) == []
    assert stopped == ["a1", "a2"]


@pytest.mark.parametrize("listing", [b"not json", b"{}", b'{"agents": [1]}'])
def test_stop_leftovers_reports_a_malformed_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, listing: bytes
) -> None:
    live, _ = fake_live(tmp_path, monkeypatch, listing)
    assert rt.stop_leftovers(live) != []


def test_stop_leftovers_reports_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    live = rt.Live(tmp_path, "pr", {})

    def tool(*argv: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(list(argv), 120)

    monkeypatch.setattr(live, "tool", tool)
    assert rt.stop_leftovers(live) != []


def test_wipe_root_does_not_chmod_through_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    root = tmp_path / "rr"
    root.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    rt.wipe_root(root)
    assert not root.exists()
    assert outside.stat().st_mode & 0o777 == 0o755


def test_record_costs_counts_one_result_line_per_file(tmp_path: Path) -> None:
    rt.COSTS.pop("t4", None)
    path = tmp_path / "result.json"
    path.write_text(
        '{"type": "result", "total_cost_usd": 0.5}\n{"type": "result", "total_cost_usd": 0.75}\n',
        encoding="utf-8",
    )
    live = rt.Live(tmp_path, "pr", {})
    live.record_costs("t4", path)
    assert rt.COSTS["t4"] == 0.75
    rt.COSTS.pop("t4")


PR = "https://github.com/Some-Owner/some-repo/pull/1"


def test_repo_id_of_is_derived_from_the_pull_request_url() -> None:
    assert rt.repo_id_of(PR) == "github.com/Some-Owner/some-repo"
    with pytest.raises(ValueError):
        rt.repo_id_of("https://github.com/o/r/issues/1")


@pytest.mark.parametrize("suffix", ["/", "/files", "/files/x", "?diff=split", "#issuecomment-1"])
def test_repo_id_of_accepts_a_pull_request_url_suffix(suffix: str) -> None:
    assert rt.repo_id_of(PR + suffix) == "github.com/Some-Owner/some-repo"


@pytest.mark.parametrize("bad", ["/pull/1x", "/pull/", "/pulls/1", "/pull/1 x"])
def test_repo_id_of_rejects_other_shapes(bad: str) -> None:
    with pytest.raises(ValueError):
        rt.repo_id_of("https://github.com/o/r" + bad)


@pytest.mark.parametrize(
    ("candidate", "same"),
    [
        ("https://github.com/some-owner/SOME-REPO/pull/2", True),
        ("https://github.com/other/some-repo/pull/2", False),
        ("--config", False),
        ("https://example.com/Some-Owner/some-repo/pull/2", False),
        ("", False),
        (None, False),
    ],
)
def test_same_repo_pr(candidate: str | None, same: bool) -> None:
    assert rt.same_repo_pr(candidate, PR) is same
