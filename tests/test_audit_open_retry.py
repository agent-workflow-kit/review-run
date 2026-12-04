"""``audit._open_safe`` retries an ``O_CREAT`` open that answers ENOENT (macOS race, issue #44)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from review_run import audit


def _enoent_then_real(times: int, calls: list[int], real_open: object) -> object:
    def fake(name: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        calls.append(flags)
        if len(calls) <= times:
            raise FileNotFoundError(2, "No such file or directory", name)
        return real_open(name, flags, mode, dir_fd=dir_fd)  # type: ignore[operator]

    return fake


def test_a_create_open_that_answers_enoent_once_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(1, calls, os.open))
    try:
        fd = audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT)  # noqa: SLF001
    finally:
        os.close(dir_fd)
    os.close(fd)
    assert len(calls) == 2 and (tmp_path / "a.jsonl").exists()


def test_a_persistent_enoent_still_fails_after_the_bounded_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(10_000, calls, os.open))
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("a.jsonl", dir_fd, os.O_RDWR | os.O_CREAT)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(calls) == audit._CREATE_RETRIES  # noqa: SLF001


def test_an_open_without_create_is_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    monkeypatch.setattr(os, "open", _enoent_then_real(10_000, calls, os.open))
    try:
        with pytest.raises(FileNotFoundError):
            audit._open_safe("missing.jsonl", dir_fd, os.O_RDWR)  # noqa: SLF001
    finally:
        monkeypatch.undo()
        os.close(dir_fd)
    assert len(calls) == 1
