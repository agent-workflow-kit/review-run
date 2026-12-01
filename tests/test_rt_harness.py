"""Unit tests of the helpers of the live round-trip harness (no network, no billed run)."""

from __future__ import annotations

import json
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
