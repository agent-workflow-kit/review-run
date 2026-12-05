"""The install phase and its filtered proxy against the real ``bwrap`` (design D-55, issue #47).

No real network is used: the "registry" is a local TCP server on 127.0.0.1, which the production
policy would refuse (a loopback address). ``UnsafeTestHooks`` points one allowed *name* at it for the
tests that need a successful tunnel; the refusal tests leave the production address check on. The
install commands are tiny Python programs run by the host's own ``/usr/bin/python3`` inside the
sandbox.
"""

# ruff: noqa: E501

from __future__ import annotations

import errno
import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from review_run import installrun, sandbox
from review_run.coderun import RunContext
from review_run.installproxy import Proxy, ProxyLimits, UnsafeTestHooks
from tests.live.harness import Lab

PY = "/usr/bin/python3"

CONNECT_PROBE = r"""
import os, socket, sys
host = sys.argv[1]
proxy = os.environ["HTTPS_PROXY"].split("//")[1]
h, p = proxy.split(":")
s = socket.create_connection((h, int(p)), 5)
s.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n" % (host, host)).encode())
data = b""
while b"\r\n\r\n" not in data:
    chunk = s.recv(4096)
    if not chunk:
        break
    data += chunk
status = data.split(b"\r\n", 1)[0].decode("latin-1")
print("STATUS", status)
if " 200 " in status:
    s.sendall(b"ping")
    print("BODY", s.recv(100).decode("latin-1"))
"""


class Registry:
    """A local server: answers ``pong`` to ``ping`` (or sends ``payload`` and closes); counts."""

    def __init__(self, payload: bytes = b"") -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port: int = self.sock.getsockname()[1]
        self.accepted = 0
        self.payload = payload
        self.stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        self.sock.settimeout(0.1)
        while not self.stop:
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5)
            if self.payload:
                conn.sendall(self.payload)
                return
            if conn.recv(100) == b"ping":
                conn.sendall(b"pong")
        except OSError:
            pass
        finally:
            conn.close()

    def hooks(self, *, trust_address: bool = True, address: str = "127.0.0.1") -> UnsafeTestHooks:
        return UnsafeTestHooks(
            resolve=lambda host, port, timeout: [address],
            address_ok=(lambda a: True) if trust_address else None,
            port=lambda p: self.port,
        )

    def close(self) -> None:
        self.stop = True
        self.sock.close()


def install(
    lab: Lab,
    command: list[str],
    hosts: list[str] | None = None,
    hooks: UnsafeTestHooks | None = None,
    limits: ProxyLimits | None = None,
    **extra: Any,
) -> tuple[installrun.InstallOutcome, dict[str, Any], str]:
    """Run the real install phase once; returns the outcome, ``install-run.json`` and the text."""
    cfg: dict[str, Any] = {
        "command": [PY, "-c", "pass"],
        "sandbox": "required",
        "install_command": command,
        "install_allow_hosts": hosts or [],
        **extra,
    }
    env = {"PATH": os.environ.get("PATH", "")}
    with sandbox.prepare(cfg, str(lab.work), host_env=env) as plan:
        ctx = RunContext(None, cfg, lab.run_dir, "run-live", plan, env)  # pyright: ignore[reportArgumentType]
        factory = None
        if hooks is not None or limits is not None:
            factory = lambda d, h, lim: Proxy(d, h, limits or lim, test_hooks=hooks)  # noqa: E731
        outcome = installrun.run_install(ctx, proxy_factory=factory)
    path = lab.run_dir / installrun.INSTALL_RUN_NAME
    doc: dict[str, Any] = json.loads(path.read_text()) if path.exists() else {}
    text_path = lab.run_dir / installrun.INSTALL_TEXT_NAME
    text = text_path.read_text(encoding="utf-8") if text_path.exists() else ""
    return outcome, doc, text


def process_with(marker: str) -> list[int]:
    """Host processes whose command line holds ``marker`` (the test's own children only)."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if marker.encode() in cmd:
            found.append(int(entry.name))
    return found


def probe(host: str) -> list[str]:
    return [PY, "-c", CONNECT_PROBE, host]


def test_the_install_command_reaches_an_allowed_host_through_the_proxy(lab: Lab) -> None:
    registry = Registry()
    try:
        outcome, doc, text = install(lab, probe("pypi.org:443"), ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert outcome.ok, text
    assert "STATUS HTTP/1.1 200" in text and "BODY pong" in text
    assert registry.accepted == 1
    assert (
        doc["status"] == "ok" and doc["network"] == "proxy" and doc["allow_hosts"] == ["pypi.org"]
    )
    event = doc["proxy"]["events"][0]
    assert (event["host"], event["verdict"], event["bytes_up"], event["bytes_down"]) == (
        "pypi.org", "allowed", 4, 4,
    )  # fmt: skip
    assert doc["proxy"]["denied"] == 0


@pytest.mark.parametrize(
    "target",
    [
        "example.org:443",  # well formed, not allowed
        "sub.pypi.org:443",  # no suffix match
        "pypi.org:80",  # wrong port
        "127.0.0.1:443",
        "169.254.169.254:443",  # cloud metadata
        "[::1]:443",
        "10.0.0.1:443",
        "192.168.0.1:443",
        "2130706433:443",  # decimal form of 127.0.0.1
        "0x7f.0.0.1:443",
        "localhost:443",
        "user@pypi.org:443",
    ],
)
def test_every_other_destination_is_refused_without_reaching_the_upstream(
    lab: Lab, target: str
) -> None:
    registry = Registry()
    try:
        outcome, doc, text = install(lab, probe(target), ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert outcome.kind == "ran"
    status = [line for line in text.splitlines() if line.startswith("STATUS")]
    assert status and " 200 " not in status[0], text
    assert registry.accepted == 0
    assert doc["proxy"]["denied"] == 1
    assert all(e["verdict"] == "denied" for e in doc["proxy"]["events"])


def test_an_allowed_name_that_resolves_to_a_private_address_is_refused(lab: Lab) -> None:
    """The production address check (no ``address_ok`` override): metadata and loopback answers."""
    registry = Registry()
    try:
        for address in ("169.254.169.254", "127.0.0.1", "10.1.2.3", "::1"):
            outcome, doc, text = install(
                lab,
                probe("pypi.org:443"),
                ["pypi.org"],
                registry.hooks(trust_address=False, address=address),
            )
            assert " 200 " not in text
            assert doc["proxy"]["events"][0]["reason"] == "address_refused"
    finally:
        registry.close()
    assert registry.accepted == 0


def test_the_install_command_has_no_other_way_out(lab: Lab) -> None:
    registry = Registry()
    script = rf"""
import socket
for target in (("127.0.0.1", {registry.port}), ("93.184.216.34", 443), ("169.254.169.254", 80)):
    try:
        socket.create_connection(target, 2).close()
        print("CONNECTED", target)
    except OSError as e:
        print("NOPE", target[0], e.errno)
try:
    print("RESOLVED", socket.gethostbyname("pypi.org"))
except OSError:
    print("NORESOLVE")
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.sendto(b"x", ("8.8.8.8", 53)); print("UDP-SENT")
except OSError as e:
    print("UDP-NOPE", e.errno)
"""
    try:
        outcome, doc, text = install(lab, [PY, "-c", script], ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert "CONNECTED" not in text and "RESOLVED" not in text, text
    nope = {tuple(line.split()[1:]) for line in text.splitlines() if line.startswith("NOPE ")}
    assert nope == {
        ("127.0.0.1", str(errno.ECONNREFUSED)),  # the sandbox's own lo: nothing listens there
        ("93.184.216.34", str(errno.ENETUNREACH)),  # no route out of the namespace
        ("169.254.169.254", str(errno.ENETUNREACH)),
    }, text
    assert "NORESOLVE" in text and "UDP-NOPE" in text
    assert registry.accepted == 0


def test_an_install_without_hosts_has_no_network_proxy_or_socket(lab: Lab) -> None:
    script = r"""
import os, socket
print("PROXYVARS", [k for k in os.environ if "proxy" in k.lower()])
print("RR", os.path.exists("/rr"))
try:
    socket.create_connection(("127.0.0.1", 3128), 1)
    print("LISTENER")
except OSError:
    print("NOLISTENER")
"""
    outcome, doc, text = install(lab, [PY, "-c", script])
    assert outcome.ok, text
    assert "PROXYVARS []" in text and "RR False" in text and "NOLISTENER" in text
    assert doc["network"] == "none" and doc["proxy"] is None and doc["allow_hosts"] == []
    assert not list(lab.run_dir.glob(".rr-proxy-*"))


def test_the_main_run_has_no_network_proxy_socket_or_variables_after_an_install(lab: Lab) -> None:
    registry = Registry()
    try:
        outcome, doc, text = install(
            lab,
            [PY, "-c", "import os; open('installed.txt', 'w').write('deps'); print('wrote')"],
            ["pypi.org"],
            registry.hooks(),
        )
        assert outcome.ok, text
    finally:
        registry.close()
    script = r"""
import os, socket
print("FILE", open("installed.txt").read())
print("PROXYVARS", [k for k in os.environ if "proxy" in k.lower()])
print("RR", os.path.exists("/rr"))
try:
    socket.create_connection(("127.0.0.1", 3128), 1)
    print("LISTENER")
except OSError:
    print("NOLISTENER")
print("NET", sorted(os.listdir("/sys/class/net")) if os.path.isdir("/sys/class/net") else "-")
"""
    result = lab.run([PY, "-c", script])
    assert "FILE deps" in result.out  # the workspace is the one thing that carries over
    assert "PROXYVARS []" in result.out and "RR False" in result.out
    assert "NOLISTENER" in result.out
    assert result.doc["status"] == "ok"


def test_after_the_phase_the_proxy_and_everything_it_started_are_gone(lab: Lab) -> None:
    marker = f"rr-install-marker-{os.getpid()}-{time.monotonic_ns()}"
    script = (
        "import os, subprocess\n"
        f"subprocess.Popen(['/bin/sh', '-c', 'exec sleep 3000 # {marker}'], start_new_session=True)\n"
        "os.system('sleep 1')\n"
    )
    registry = Registry()
    try:
        outcome, doc, text = install(lab, [PY, "-c", script], ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert outcome.kind == "ran", text
    time.sleep(0.3)
    assert process_with(marker) == []
    assert process_with("forward.py") == []
    assert not list(lab.run_dir.glob(".rr-proxy-*"))  # directory and socket removed
    assert not list(lab.run_dir.glob("**/proxy.sock"))


def test_an_install_that_times_out_is_killed_with_its_descendants(lab: Lab) -> None:
    marker = f"rr-install-timeout-{os.getpid()}-{time.monotonic_ns()}"
    script = (
        "import subprocess, time\n"
        f"subprocess.Popen(['/bin/sh', '-c', 'exec sleep 3000 # {marker}'], start_new_session=True)\n"
        "time.sleep(3000)\n"
    )
    registry = Registry()
    began = time.monotonic()
    try:
        outcome, doc, text = install(
            lab, [PY, "-c", script], ["pypi.org"], registry.hooks(), install_timeout="1s"
        )
    finally:
        registry.close()
    assert time.monotonic() - began < 30
    assert doc["status"] == "failed" and doc["timed_out"] is True
    assert not outcome.ok
    time.sleep(0.3)
    assert process_with(marker) == []
    assert process_with("forward.py") == []


def test_the_install_output_is_capped(lab: Lab) -> None:
    script = (
        "import sys\nfor _ in range(2000): sys.stdout.write('x' * 1000 + '\\n'); sys.stdout.flush()"
    )
    outcome, doc, text = install(lab, [PY, "-c", script], install_max_output_bytes=4096)
    assert doc["truncated"] is True
    assert doc["bytes"] <= 4096 and len(text.encode()) <= 4096


def test_a_failing_install_is_a_result_not_a_skip(lab: Lab) -> None:
    outcome, doc, text = install(lab, [PY, "-c", "import sys; print('boom'); sys.exit(7)"])
    assert outcome.kind == "ran" and not outcome.ok
    assert doc["status"] == "failed" and doc["exit_code"] == 7 and doc["reason"] is None


def test_the_download_budget_closes_the_tunnel(lab: Lab) -> None:
    registry = Registry(payload=b"z" * (1024 * 1024))
    script = r"""
import os, socket
h, p = os.environ["HTTPS_PROXY"].split("//")[1].split(":")
s = socket.create_connection((h, int(p)), 5)
s.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
total = 0
while True:
    b = s.recv(65536)
    if not b:
        break
    total += len(b)
print("TOTAL", total)
"""
    try:
        outcome, doc, text = install(
            lab, [PY, "-c", script], ["pypi.org"], registry.hooks(),
            install_max_download_bytes=65536,
        )  # fmt: skip
    finally:
        registry.close()
    total = int(text.split("TOTAL ")[1].split()[0])
    assert total <= 65536 + len("HTTP/1.1 200 Connection Established\r\n\r\n")
    assert doc["proxy"]["limit_hit"] == "download" and doc["proxy"]["bytes_down"] <= 65536


def test_killing_the_forwarder_only_cuts_the_install_off(lab: Lab) -> None:
    """The listener works first (a tunnel is opened and answered ``pong``), the forwarder is found
    and killed, and only then does the port refuse: ``CUT-OFF`` is not what a forwarder that never
    started would print."""
    script = r"""
import os, signal, socket, time

def tunnel():
    s = socket.create_connection(("127.0.0.1", 3128), 5)
    s.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    if b" 200 " not in data.split(b"\r\n", 1)[0]:
        return None
    s.sendall(b"ping")
    return s.recv(100)

print("BEFORE", tunnel())
killed = 0
for pid in os.listdir("/proc"):
    if pid.isdigit() and int(pid) != os.getpid():
        try:
            if b"/rr/forward.py" in open(f"/proc/{pid}/cmdline", "rb").read():
                os.kill(int(pid), signal.SIGKILL)
                killed += 1
        except OSError:
            pass
print("KILLED", killed)
time.sleep(0.5)
try:
    socket.create_connection(("127.0.0.1", 3128), 1)
    print("STILL-LISTENING")
except OSError:
    print("CUT-OFF")
"""
    registry = Registry()
    try:
        outcome, doc, text = install(lab, [PY, "-c", script], ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert "BEFORE b'pong'" in text, text  # the forwarder and the proxy worked
    assert "KILLED 0" not in text and "KILLED " in text, text  # and it was there to be killed
    assert "CUT-OFF" in text and "STILL-LISTENING" not in text, text
    assert registry.accepted == 1


def test_the_command_can_talk_to_the_socket_directly_and_is_judged_the_same(lab: Lab) -> None:
    script = r"""
import socket
s = socket.socket(socket.AF_UNIX); s.connect("/rr/proxy.sock")
s.sendall(b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n")
print("DIRECT", s.recv(100).split(b"\r\n")[0].decode())
try:
    import os
    os.unlink("/rr/proxy.sock"); print("UNLINKED")
except OSError as e:
    print("UNLINK-FAILED", e.errno)
"""
    registry = Registry()
    try:
        outcome, doc, text = install(lab, [PY, "-c", script], ["pypi.org"], registry.hooks())
    finally:
        registry.close()
    assert "DIRECT HTTP/1.1 403" in text and "UNLINKED" not in text
    assert registry.accepted == 0


def test_without_python_for_the_forwarder_the_code_run_is_skipped(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(installrun, "_python", lambda: None)
    outcome, doc, _ = install(lab, [PY, "-c", "pass"], ["pypi.org"])
    assert (outcome.kind, outcome.reason) == ("skipped", "sandbox_unavailable")
    assert doc["status"] == "skipped" and doc["reason"] == "sandbox_unavailable"


def test_the_main_command_runs_after_the_install_in_the_same_workspace(lab: Lab) -> None:
    outcome, doc, text = install(
        lab, [PY, "-c", "open('dep.txt', 'w').write('1')"], install_timeout="30s"
    )
    assert outcome.ok
    result = lab.run([PY, "-c", "print(open('dep.txt').read())"])
    assert result.doc["status"] == "ok" and "1" in result.out
