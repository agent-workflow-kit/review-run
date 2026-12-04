"""The macOS process identity source (issue #44): ``ps`` and ``sysctl`` through the gateway.

The unit tests run everywhere with a fake gateway and a fake ``/proc`` absence; the real-OS test
at the end runs on macOS only.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from review_run import procid
from review_run.gateway import CallTimeout, CompletedRun, ToolMissing
from review_run.procid import ProcIdentity, check, current, identity_of
from review_run.store import BUSY_TIMEOUT_MS
from tests.fake_gateway import Call, FakeGateway

BOOT = "5A3E1C0E-1111-4222-8333-444455556666"
# 2026-12-03 10:11:12 UTC
EPOCH = "1796292672"
LSTART = "Thu Dec  3 10:11:12 2026"

PS = "/bin/ps"
SYSCTL = "/usr/sbin/sysctl"


def _done(stdout: str, code: int = 0, stderr: str = "") -> CompletedRun:
    return CompletedRun((), code, stdout, stderr)


@pytest.fixture
def mac(fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeGateway:
    """No /proc, platform darwin, a working sysctl; ps scripted per test."""
    monkeypatch.setattr(procid, "_BOOT_ID", tmp_path / "no-such-boot-id")
    monkeypatch.setattr(procid, "_PLATFORM", "darwin")
    fake_gateway.script(SYSCTL, _done(BOOT + "\n"))
    return fake_gateway


def test_identity_text_format_matches_the_linux_shape(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    ident = identity_of(4242)
    assert ident == ProcIdentity(4242, f"{BOOT}:{EPOCH}")
    assert ident is not None and ident.text() == f"4242:{BOOT}:{EPOCH}"
    assert ProcIdentity.parse(ident.text()) == ident


def test_ps_and_sysctl_are_absolute_with_a_fixed_environment(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    identity_of(4242)
    argvs = [c.argv for c in mac.calls]
    assert (PS, "-o", "lstart=", "-p", "4242") in argvs
    assert (SYSCTL, "-n", "kern.bootsessionuuid") in argvs
    for call in mac.calls:
        assert call.env is not None
        assert call.env["TZ"] == "UTC" and call.env["LC_ALL"] == "C"
        assert set(call.env) == {"PATH", "TZ", "LC_ALL"}


def test_lstart_is_read_as_utc_whatever_the_process_timezone(
    mac: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fake ps prints the same instant in the TZ of the call env, as the real ps does: the
    result is the UTC epoch only if the call pins ``TZ=UTC`` (and the parse adds no offset)."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")  # the process zone must not leak in
    offsets = {"UTC": 0, "America/Los_Angeles": -8 * 3600}

    def ps(call: Call) -> CompletedRun:
        assert call.env is not None
        shifted = int(EPOCH) + offsets[call.env["TZ"]]
        text = time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(shifted))
        return _done(text + "\n")

    mac.script(PS, ps)
    ident = identity_of(7)
    assert ident is not None and ident.start.endswith(f":{EPOCH}")
    ps_calls = [c for c in mac.calls if c.argv[0] == PS]
    assert ps_calls and all(c.env is not None and c.env["TZ"] == "UTC" for c in ps_calls)


def test_lstart_parsing_does_not_depend_on_the_process_locale(
    mac: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise ValueError("locale dependent strptime used")

    monkeypatch.setattr(time, "strptime", boom)
    mac.script(PS, _done(LSTART + "\n"))
    ident = identity_of(7)
    assert ident is not None and ident.start.endswith(f":{EPOCH}")


def test_the_macos_subprocess_timeouts_fit_inside_the_store_busy_timeout(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    check(ProcIdentity(5, f"{BOOT}:{EPOCH}"))
    assert len(mac.calls) == 2
    assert sum(c.timeout for c in mac.calls) < BUSY_TIMEOUT_MS / 1000


def test_single_digit_day_and_padding_are_normalized(mac: FakeGateway) -> None:
    mac.script(PS, _done("  Thu Dec  3 10:11:12 2026  \n"))
    ident = identity_of(7)
    assert ident is not None and ident.start.endswith(f":{EPOCH}")


def test_a_missing_process_has_no_identity_and_is_dead(mac: FakeGateway) -> None:
    mac.script(PS, _done("", code=1))
    assert identity_of(99999) is None
    assert check(ProcIdentity(99999, f"{BOOT}:{EPOCH}")) is False


def test_check_matches_alive_and_detects_reuse(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    assert check(ProcIdentity(5, f"{BOOT}:{EPOCH}")) is True
    # the same PID started one second later is a different process
    assert check(ProcIdentity(5, f"{BOOT}:{int(EPOCH) - 1}")) is False


def test_other_boot_session_means_dead(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    assert check(ProcIdentity(5, f"OTHER-BOOT:{EPOCH}")) is False


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        "\n",
        "not a date\n",
        "Thu Dec 32 10:11:12 2026\n",
        "Thu Dec  3 25:11:12 2026\n",
        "x" * 500,
    ],
)
def test_unparseable_ps_output_is_inconclusive_not_dead(mac: FakeGateway, garbage: str) -> None:
    mac.script(PS, _done(garbage))
    assert identity_of(5) is None
    assert check(ProcIdentity(5, f"{BOOT}:{EPOCH}")) is None


@pytest.mark.parametrize("failure", [ToolMissing("ps"), CallTimeout("slow")])
def test_ps_unavailable_is_inconclusive(mac: FakeGateway, failure: Exception) -> None:
    mac.script(PS, failure)  # type: ignore[arg-type]
    assert identity_of(5) is None
    assert check(ProcIdentity(5, f"{BOOT}:{EPOCH}")) is None


def test_ps_failing_with_a_message_is_inconclusive_not_dead(mac: FakeGateway) -> None:
    mac.script(PS, _done("", code=1, stderr="ps: Operation not permitted"))
    assert check(ProcIdentity(5, f"{BOOT}:{EPOCH}")) is None


def test_no_boot_session_is_inconclusive(
    fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(procid, "_BOOT_ID", tmp_path / "none")
    monkeypatch.setattr(procid, "_PLATFORM", "darwin")
    fake_gateway.script(SYSCTL, _done("", code=1))
    fake_gateway.script(PS, _done(LSTART + "\n"))
    assert identity_of(5) is None
    assert check(ProcIdentity(5, f"{BOOT}:{EPOCH}")) is None


def test_boot_session_output_is_validated(mac: FakeGateway) -> None:
    mac.scripts[SYSCTL] = [_done("bad value; rm -rf /\n")]
    mac.script(PS, _done(LSTART + "\n"))
    assert identity_of(5) is None


@pytest.mark.parametrize("pid", [0, -1])
def test_non_positive_pid_runs_nothing(mac: FakeGateway, pid: int) -> None:
    assert identity_of(pid) is None
    assert mac.calls == []


def test_current_uses_the_source(mac: FakeGateway) -> None:
    mac.script(PS, _done(LSTART + "\n"))
    me = current()
    assert me == ProcIdentity(os.getpid(), f"{BOOT}:{EPOCH}")


def test_current_without_any_source_is_a_never_matching_placeholder(
    fake_gateway: FakeGateway, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(procid, "_BOOT_ID", tmp_path / "none")
    monkeypatch.setattr(procid, "_PLATFORM", "freebsd")
    me = current()
    assert me.start == "unknown:0"
    assert check(me) is None
    assert fake_gateway.calls == []


def test_a_placeholder_identity_is_inconclusive_once_ps_works_again(mac: FakeGateway) -> None:
    mac.script(PS, _done("", code=2, stderr="ps: transient failure"), _done(LSTART + "\n"))
    placeholder = current()
    assert placeholder.start == "unknown:0"
    # ps works now: the real identity differs from the placeholder, which must not mean dead
    assert check(placeholder) is None


def test_a_placeholder_identity_is_inconclusive_on_linux_style_proc(
    fake_gateway: FakeGateway,
) -> None:
    if not procid._BOOT_ID.exists():  # pyright: ignore[reportPrivateUsage]
        pytest.skip("needs /proc")
    assert check(ProcIdentity(os.getpid(), "unknown:0")) is None


def test_linux_never_uses_the_gateway(fake_gateway: FakeGateway) -> None:
    # On a machine with /proc the gateway is not consulted (an unscripted call would raise).
    if not procid._BOOT_ID.exists():  # pyright: ignore[reportPrivateUsage]
        pytest.skip("needs /proc")
    me = current()
    assert check(me) is True
    assert fake_gateway.calls == []


@pytest.mark.real_process_table
@pytest.mark.skipif(sys.platform != "darwin", reason="reads the real macOS process table")
def test_real_macos_identity_roundtrip() -> None:
    me = current()
    assert me.pid == os.getpid()
    assert me.start != "unknown:0"
    assert check(me) is True
    assert ProcIdentity.parse(me.text()) == me
    assert check(ProcIdentity(me.pid, me.start.rpartition(":")[0] + ":1")) is False

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        ident = identity_of(child.pid)
        assert ident is not None and check(ident) is True
    finally:
        child.kill()
        child.wait(timeout=10)
    deadline = time.monotonic() + 5
    while check(ident) is not False and time.monotonic() < deadline:
        time.sleep(0.05)
    assert check(ident) is False
