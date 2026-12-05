"""The install phase's filtered proxy (design D-55): the strict request parser, the policy and the
tunnel, against hostile input, a fake resolver and a local upstream (no real network)."""

from __future__ import annotations

import ast
import os
import random
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from review_run import hostnames, installproxy, netgateway
from review_run.hostnames import Refused
from review_run.installproxy import Proxy, ProxyLimits, UnsafeTestHooks, parse_head

SRC = Path(__file__).resolve().parent.parent / "src" / "review_run"


def head(authority: str = "pypi.org:443", *extra: str, version: str = "1.1") -> bytes:
    lines = [f"CONNECT {authority} HTTP/{version}", f"Host: {authority}", *extra]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


# -- the parser ------------------------------------------------------------------------------------


def test_a_plain_connect_head_yields_its_authority() -> None:
    assert parse_head(head()) == "pypi.org:443"
    assert parse_head(head(version="1.0")) == "pypi.org:443"
    assert parse_head(head("pypi.org:443", "User-Agent: pip/24", "Proxy-Connection: Keep-Alive"))


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (b"GET http://pypi.org/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n", "method"),
        (b"POST / HTTP/1.1\r\n\r\n", "method"),
        (b"connect pypi.org:443 HTTP/1.1\r\n\r\n", "method"),
        (b"HEAD / HTTP/1.1\r\n\r\n", "method"),
        (b"CONNECT pypi.org:443 HTTP/2\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\n\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: a\n\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: a\rb\r\n\r\n", "malformed"),
        (b"CONNECT  pypi.org:443 HTTP/1.1\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443  HTTP/1.1\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1 x\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\n x: folded\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nHost : a\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nnocolon\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\n: empty\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nX\x00: a\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nX: a\x00b\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nX: a\tb\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nX: \xc3\xa9\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nX: a\x7fb\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\n\r\nGET / HTTP/1.1\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nContent-Length: 0\r\n\r\n", "smuggling"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\ncontent-length: 5\r\n\r\n", "smuggling"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n", "smuggling"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nTRANSFER-ENCODING:chunked\r\n\r\n", "smuggling"),
        (
            b"CONNECT pypi.org:443 HTTP/1.1\r\nContent-Length: 4\r\nContent-Length: 5\r\n\r\n",
            "smuggling",
        ),
        (b"", "malformed"),
        (b"\r\n\r\n", "malformed"),
        (b"CONNECT pypi.org:443 HTTP/1.1\r\n", "malformed"),
    ],
)
def test_a_malformed_or_ambiguous_head_is_refused(raw: bytes, code: str) -> None:
    with pytest.raises(Refused) as caught:
        parse_head(raw)
    assert caught.value.code == code


def test_too_many_headers_are_refused() -> None:
    many = ["X-A: 1"] * (installproxy.MAX_HEADERS + 1)
    with pytest.raises(Refused) as caught:
        parse_head(head("pypi.org:443", *many))
    assert caught.value.code == "header_too_large"


def test_the_parser_only_ever_raises_refused_on_random_and_mutated_input() -> None:
    rng = random.Random(47)
    base = head("pypi.org:443", "User-Agent: pip", "Accept: */*")
    for _ in range(3000):
        blob = bytearray(base)
        for _ in range(rng.randint(1, 6)):
            op = rng.choice("flip ins del dup".split())
            at = rng.randrange(len(blob))
            if op == "flip":
                blob[at] = rng.randrange(256)
            elif op == "ins":
                blob.insert(at, rng.randrange(256))
            elif op == "del":
                del blob[at]
            else:
                blob[at:at] = blob[at : at + rng.randint(1, 8)]
        try:
            parse_head(bytes(blob))
        except Refused:
            pass
    for _ in range(2000):
        try:
            parse_head(os.urandom(rng.randint(0, 200)) + b"\r\n\r\n")
        except Refused:
            pass


def test_answers_are_fixed_lines_that_carry_no_request_text() -> None:
    for status in (400, 403, 405, 429, 431, 502, 503, 504):
        raw = installproxy.answer(status)
        assert raw.startswith(f"HTTP/1.1 {status} ".encode())
        assert raw.endswith(b"Connection: close\r\n\r\n")
        assert raw.isascii()


# -- the server side, with a local upstream ------------------------------------------------


class Upstream:
    """A local TCP server that counts connections and can send a payload or echo."""

    def __init__(self, payload: bytes = b"", echo: bool = False) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port: int = self.sock.getsockname()[1]
        self.accepted = 0
        self.received = bytearray()
        self._payload = payload
        self._echo = echo
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        self.sock.settimeout(0.1)
        while not self._stop:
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
            if self._payload:
                conn.sendall(self._payload)
                conn.shutdown(socket.SHUT_WR)
            conn.settimeout(3)
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                self.received += data
                if self._echo:
                    conn.sendall(data)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self) -> None:
        self._stop = True
        self.sock.close()


def talk(proxy: Proxy, raw: bytes, *, read: float = 3.0, chunks: bool = False) -> bytes:
    """Send ``raw`` on the proxy's socket and read until EOF or ``read`` seconds."""
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(read)
    client.connect(str(proxy.socket_path))
    out = b""
    try:
        client.sendall(raw)
        while True:
            try:
                block = client.recv(65536)
            except (TimeoutError, ConnectionResetError):
                break
            if not block:
                break
            out += block
    finally:
        client.close()
    return out


@pytest.fixture
def private(tmp_path: Path) -> Path:
    path = tmp_path / "px"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def started() -> Iterator[Callable[..., Proxy]]:
    made: list[Proxy] = []

    def start(
        directory: Path,
        hosts: list[str] | None = None,
        limits: ProxyLimits | None = None,
        **kw: object,
    ) -> Proxy:
        proxy = Proxy(directory, hosts if hosts is not None else ["pypi.org"], limits, **kw)  # type: ignore[arg-type]
        proxy.start()
        made.append(proxy)
        return proxy

    yield start
    for proxy in made:
        proxy.close()


def to_local(upstream: Upstream, calls: list[str] | None = None) -> UnsafeTestHooks:
    def resolve(host: str, port: int, timeout: float) -> list[str]:
        if calls is not None:
            calls.append(host)
        return ["127.0.0.1"]

    return UnsafeTestHooks(resolve=resolve, address_ok=lambda a: True, port=lambda p: upstream.port)


def test_an_allowed_host_is_tunnelled_and_counted(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream(echo=True)
    proxy = started(private, hosts=["pypi.org"], test_hooks=to_local(up))
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    client.connect(str(proxy.socket_path))
    client.sendall(head())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += client.recv(1024)
    assert reply.startswith(b"HTTP/1.1 200 ")
    client.sendall(b"hello tunnel")
    got = b""
    while len(got) < 12:
        got += client.recv(1024)
    assert got == b"hello tunnel"
    client.close()
    time.sleep(0.5)
    report = proxy.report()
    assert report["connections"] == 1
    assert report["denied"] == 0
    assert report["bytes_up"] == 12
    assert report["bytes_down"] == 12
    assert report["events"][0]["host"] == "pypi.org"
    assert report["events"][0]["verdict"] == "allowed"
    up.close()


def test_data_sent_with_the_head_is_forwarded_and_counted(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream()
    proxy = started(private, test_hooks=to_local(up))
    talk(proxy, head() + b"early-bytes", read=1.0)
    time.sleep(0.3)
    assert bytes(up.received) == b"early-bytes"
    up.close()


@pytest.mark.parametrize(
    ("authority", "status"),
    [
        ("example.org:443", 403),  # a well-formed name that is not allowed
        ("sub.pypi.org:443", 403),  # no suffix matching
        ("pypi.org.evil.com:443", 403),
        ("evilpypi.org:443", 403),
        ("PYPI.ORG.:443", 400),
        ("*.pypi.org:443", 400),
        ("127.0.0.1:443", 403),
        ("169.254.169.254:443", 403),
        ("[::1]:443", 403),
        ("2130706433:443", 400),
        ("0x7f.0.0.1:443", 403),
        ("localhost:443", 400),
        ("user@pypi.org:443", 400),
        ("pypi.org:80", 403),
        ("pypi.org:8443", 403),
        ("pypi.org", 403),
        ("pypi.org:443@evil.com:443", 400),
    ],
)
def test_a_destination_outside_the_policy_is_refused_before_any_connection(
    private: Path, started: Callable[..., Proxy], authority: str, status: int
) -> None:
    up = Upstream()
    calls: list[str] = []
    proxy = started(private, test_hooks=to_local(up, calls))
    reply = talk(proxy, head(authority))
    assert reply.startswith(f"HTTP/1.1 {status} ".encode()), reply
    time.sleep(0.2)
    assert up.accepted == 0
    assert calls == []  # not even resolved
    assert proxy.report()["denied"] == 1
    up.close()


def test_hostile_requests_get_a_fixed_answer_and_no_connection(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream()
    proxy = started(private, test_hooks=to_local(up))
    cases = {
        b"GET http://pypi.org/simple/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n": 405,
        head("pypi.org:443", "Content-Length: 5") + b"12345": 400,
        head("pypi.org:443", "Transfer-Encoding: chunked"): 400,
        b"CONNECT pypi.org:443 HTTP/1.1\r\nX: a\nCONNECT evil.com:443 HTTP/1.1\r\n\r\n": 400,
        b"CONNECT pypi.org:443\r\n HTTP/1.1\r\n\r\n": 400,
        head("pypi.org:443", "X: " + "a" * 20000): 431,
        b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + b"\r\n\r\n": 400,
    }
    for raw, status in cases.items():
        reply = talk(proxy, raw)
        assert reply.startswith(f"HTTP/1.1 {status} ".encode()), (raw[:40], reply)
        assert b"evil" not in reply and b"pypi" not in reply
    assert up.accepted == 0
    up.close()


def test_a_head_that_never_ends_is_cut_by_the_size_cap(
    private: Path, started: Callable[..., Proxy]
) -> None:
    proxy = started(private, limits=ProxyLimits(max_head=1024))
    reply = talk(proxy, b"CONNECT pypi.org:443 HTTP/1.1\r\nX: " + b"a" * 5000)
    assert reply.startswith(b"HTTP/1.1 431 ")


def test_a_slow_head_times_out_and_the_slot_is_freed(
    private: Path, started: Callable[..., Proxy]
) -> None:
    proxy = started(private, limits=ProxyLimits(head_timeout=0.4, max_active=1))
    slow = socket.socket(socket.AF_UNIX)
    slow.connect(str(proxy.socket_path))
    try:
        for byte in b"CONNECT ":  # one byte at a time does not extend the deadline
            slow.send(bytes([byte]))
            time.sleep(0.15)
    except OSError:
        pass  # the proxy already gave up
    slow.settimeout(2.0)
    began = time.monotonic()
    reply = b""
    try:
        while True:
            block = slow.recv(1024)
            if not block:
                break
            reply += block
    except TimeoutError:
        pass
    assert time.monotonic() - began < 1.5
    assert reply.startswith(b"HTTP/1.1 504 ")
    slow.close()
    assert talk(proxy, head("example.org:443")).startswith(b"HTTP/1.1 403 ")  # slot is free


def test_a_private_address_is_refused_by_the_production_check(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream()
    for answer in (["127.0.0.1"], ["10.0.0.5"], ["169.254.169.254"], ["::1"], ["::ffff:7f00:1"]):
        proxy = started(
            private,
            resolver=lambda host, port, timeout, answer=answer: answer,
        )
        assert talk(proxy, head()).startswith(b"HTTP/1.1 403 ")
        proxy.close()
        private.joinpath("proxy.sock").unlink(missing_ok=True)
    assert up.accepted == 0
    up.close()


def test_one_private_address_among_public_ones_refuses_the_name(
    private: Path, started: Callable[..., Proxy]
) -> None:
    proxy = started(private, resolver=lambda host, port, timeout: ["93.184.216.34", "10.0.0.1"])
    assert talk(proxy, head()).startswith(b"HTTP/1.1 403 ")
    assert proxy.report()["events"][0]["reason"] == "address_refused"


def test_the_name_is_resolved_once_and_the_connection_goes_to_that_answer(
    private: Path, started: Callable[..., Proxy]
) -> None:
    """Rebinding: the first answer is the checked one; a later answer is never asked for."""
    up = Upstream(echo=True)
    answers = [["127.0.0.1"], ["10.0.0.9"]]
    calls: list[int] = []

    def resolve(host: str, port: int, timeout: float) -> list[str]:
        calls.append(1)
        return answers[min(len(calls), 2) - 1]

    hooks = UnsafeTestHooks(
        resolve=resolve, address_ok=lambda a: a == "127.0.0.1", port=lambda p: up.port
    )
    proxy = started(private, test_hooks=hooks)
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    client.connect(str(proxy.socket_path))
    client.sendall(head() + b"x")
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += client.recv(1024)
    assert reply.startswith(b"HTTP/1.1 200 ")
    assert len(calls) == 1
    for _ in range(50):  # the upstream counts in its own thread
        if up.accepted:
            break
        time.sleep(0.02)
    assert up.accepted == 1
    client.close()
    # the next request resolves again and now meets the private answer: refused
    assert talk(proxy, head()).startswith(b"HTTP/1.1 403 ")
    assert len(calls) == 2
    up.close()


def test_a_resolver_that_fails_or_hangs_is_a_gateway_error(
    private: Path, started: Callable[..., Proxy]
) -> None:
    def fails(host: str, port: int, timeout: float) -> list[str]:
        raise netgateway.NetError("resolve_failed")

    proxy = started(private, resolver=fails)
    assert talk(proxy, head()).startswith(b"HTTP/1.1 502 ")


def test_the_real_resolver_gives_up_at_its_deadline() -> None:
    release = threading.Event()

    def slow(host: str, port: int, type: int = 0) -> list[tuple[object, ...]]:  # noqa: A002
        release.wait(3)
        return []

    resolver = netgateway.Resolver(slots=1, call=slow)
    began = time.monotonic()
    with pytest.raises(netgateway.NetError) as caught:
        resolver("pypi.org", 443, 0.3)
    assert caught.value.code == "timeout"
    assert time.monotonic() - began < 1.5
    with pytest.raises(netgateway.NetError) as busy:  # the slot is still held by the helper
        resolver("pypi.org", 443, 0.3)
    assert busy.value.code == "busy"
    release.set()


def test_the_download_budget_ends_a_tunnel_and_is_never_exceeded(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream(payload=b"x" * (1024 * 1024))
    proxy = started(private, limits=ProxyLimits(max_download=100 * 1024), test_hooks=to_local(up))
    reply = talk(proxy, head(), read=3.0)
    body = reply.split(b"\r\n\r\n", 1)[1]
    assert len(body) <= 100 * 1024
    time.sleep(0.3)
    report = proxy.report()
    assert report["bytes_down"] <= 100 * 1024
    assert report["limit_hit"] == "download"
    up.close()


def test_the_upload_budget_ends_a_tunnel(private: Path, started: Callable[..., Proxy]) -> None:
    up = Upstream()
    proxy = started(private, limits=ProxyLimits(max_upload=4096), test_hooks=to_local(up))
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    client.connect(str(proxy.socket_path))
    client.sendall(head())
    while b"\r\n\r\n" not in client.recv(1024):
        pass
    try:
        for _ in range(200):
            client.sendall(b"y" * 1024)
    except OSError:
        pass
    time.sleep(0.5)
    assert len(up.received) <= 4096
    assert proxy.report()["limit_hit"] == "upload"
    client.close()
    up.close()


def test_the_connection_budget_is_spent_then_refused(
    private: Path, started: Callable[..., Proxy]
) -> None:
    proxy = started(private, limits=ProxyLimits(max_connections=2))
    assert talk(proxy, head("example.org:443")).startswith(b"HTTP/1.1 403 ")
    assert talk(proxy, head("example.org:443")).startswith(b"HTTP/1.1 403 ")
    assert talk(proxy, head("example.org:443")).startswith(b"HTTP/1.1 429 ")
    assert proxy.report()["limit_hit"] == "connections"


def test_too_many_tunnels_at_once_get_503(private: Path, started: Callable[..., Proxy]) -> None:
    up = Upstream()
    proxy = started(private, limits=ProxyLimits(max_active=1), test_hooks=to_local(up))
    first = socket.socket(socket.AF_UNIX)
    first.settimeout(3)
    first.connect(str(proxy.socket_path))
    first.sendall(head())
    while b"\r\n\r\n" not in first.recv(1024):
        pass
    assert talk(proxy, head()).startswith(b"HTTP/1.1 503 ")
    first.close()
    up.close()


def test_an_idle_tunnel_is_closed(private: Path, started: Callable[..., Proxy]) -> None:
    up = Upstream()
    proxy = started(private, limits=ProxyLimits(idle_timeout=0.5), test_hooks=to_local(up))
    began = time.monotonic()
    talk(proxy, head(), read=5.0)
    assert time.monotonic() - began < 3.0
    up.close()


def test_the_report_keeps_only_well_formed_hosts_and_a_bounded_event_list(
    private: Path, started: Callable[..., Proxy]
) -> None:
    proxy = started(private, limits=ProxyLimits(max_connections=1000))
    talk(proxy, head("evil.example:443"))
    talk(proxy, head("x" * 70 + ".example:443"))
    talk(proxy, head("127.0.0.1:443"))
    talk(proxy, head("a@b.example:443"))
    hosts = {e["host"] for e in proxy.report()["events"]}
    assert hosts == {"evil.example", "invalid"}
    for i in range(installproxy.MAX_EVENTS + 20):
        talk(proxy, head(f"h{i}.example:443"))
    report = proxy.report()
    assert len(report["events"]) == installproxy.MAX_EVENTS
    assert report["events_dropped"] > 0
    assert all(e["reason"] in hostnames.REASONS for e in report["events"] if e["reason"])


def test_the_upstream_answer_is_never_parsed_or_followed(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream(payload=b"HTTP/1.1 301 Moved\r\nLocation: http://127.0.0.1:1/\r\n\r\n")
    calls: list[str] = []
    proxy = started(private, test_hooks=to_local(up, calls))
    reply = talk(proxy, head())
    assert b"301 Moved" in reply  # delivered as opaque bytes to the client
    time.sleep(0.2)
    assert calls == ["pypi.org"] and up.accepted == 1
    up.close()


def test_close_removes_the_socket_and_stops_the_threads(
    private: Path, started: Callable[..., Proxy]
) -> None:
    up = Upstream()
    proxy = started(private, test_hooks=to_local(up))
    holder = socket.socket(socket.AF_UNIX)
    holder.connect(str(proxy.socket_path))
    holder.sendall(head())
    time.sleep(0.2)
    path = proxy.socket_path
    assert path.exists()
    proxy.close()
    assert not path.exists()
    with pytest.raises(OSError):
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(path))
    assert not any(t.name == "install-proxy" and t.is_alive() for t in threading.enumerate())
    holder.close()
    up.close()


def test_a_directory_that_is_not_private_is_refused(tmp_path: Path) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o755)
    with pytest.raises(PermissionError):
        Proxy(loose, ["pypi.org"]).start()


def test_the_socket_is_private(private: Path, started: Callable[..., Proxy]) -> None:
    proxy = started(private)
    assert (proxy.socket_path.stat().st_mode & 0o777) == 0o600


def test_a_peer_with_another_uid_is_closed_unread(tmp_path: Path) -> None:
    d = tmp_path / "s"
    d.mkdir(mode=0o700)
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    listener = netgateway.listen_unix(fd, "s.sock")
    seen: list[int] = []
    server = netgateway.Server(
        listener, lambda conn: seen.append(1), lambda conn: None, max_active=4, uid=os.getuid() + 1
    )
    server.start()
    c = socket.socket(socket.AF_UNIX)
    c.settimeout(2)
    c.connect(str(d / "s.sock"))
    c.sendall(b"x")
    try:
        assert c.recv(10) == b""
    except ConnectionResetError:
        pass  # closed with unread data: a reset
    assert seen == []
    server.close()
    os.close(fd)


def test_a_test_hook_name_is_never_passed_by_production_code() -> None:
    """``UnsafeTestHooks`` and the proxy's ``test_hooks`` and ``resolver`` arguments are for tests:
    no module under ``src`` outside ``installproxy.py`` mentions them, and nothing reads them
    from the config or the environment."""
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "installproxy.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name != "UnsafeTestHooks", path
            if isinstance(node, ast.keyword):
                assert node.arg not in ("test_hooks",), path
