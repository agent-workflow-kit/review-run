"""The filtered proxy of the install phase (design D-55): CONNECT to an allow-listed name, port 443.

It runs inside review-run, outside the sandbox, and listens only on a unix socket in a private
directory. The install command inside the sandbox reaches it through the bind-mounted socket (a
loopback forwarder, a gateway program, turns the tools' ``HTTPS_PROXY`` into that socket); the
sandbox keeps ``--unshare-net``. Everything that reaches this socket is hostile, the forwarder
included, so every request is judged here, alone:

1. The head is read under a size cap and a time cap and parsed strictly: ``CONNECT host:port
   HTTP/1.x`` and headers that are plain tokens; a bare LF, a control or non-ASCII byte, a folded
   line, a ``Content-Length`` or ``Transfer-Encoding`` header or any other method is refused.
   Nothing may follow the head before the 200 (in the same read or already waiting when the 200
   would be sent): that is refused, so a client waits for the 200. After the 200 the connection is
   an opaque byte pipe: no header is forwarded and no response
   is parsed, so there is nothing to smuggle into.
2. The authority is ``hostnames.parse_authority`` (exact name, port 443) and the name must be in
   the allow list (exact match after the same normalization; no wildcard, no suffix).
3. The proxy resolves the name itself, requires EVERY address to be public
   (``hostnames.address_is_public``), and connects to one of those addresses. It never resolves
   again, so a second answer cannot change where the connection goes (DNS rebinding).
4. Budgets for the whole phase: connections, bytes up (client to upstream), bytes down; per tunnel
   an idle and a total timeout; at most ``max_active`` tunnels at once.

Nothing from a request is echoed: answers are fixed lines, and the recorded host of a refused
request is kept only when it is itself a well-formed name (else ``invalid``). The report is a
closed structure (``Proxy.report``, schema ``install-run.json``).

``UnsafeTestHooks`` lets a test point an allowed name at a local server; production code never
passes it (``tests/test_installproxy.py`` pins that).
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from . import netgateway
from .hostnames import Refused, address_is_public, normalize_host, parse_authority
from .netgateway import NetError

SOCKET_NAME: Final = "proxy.sock"
ALLOWED_PORT: Final = 443
MAX_EVENTS: Final = 64
MAX_HEADERS: Final = 50

_TOKEN: Final = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_VALUE: Final = re.compile(rb"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?|")
_REQUEST: Final = re.compile(rb"CONNECT ([\x21-\x7e]+) HTTP/1\.[01]")
ESTABLISHED: Final = b"HTTP/1.1 200 Connection Established\r\n\r\n"
_STATUS: Final = {
    400: "Bad Request",
    403: "Forbidden",
    405: "Method Not Allowed",
    408: "Request Timeout",
    429: "Too Many Requests",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}
_REFUSAL_STATUS: Final = {
    "malformed": 400,
    "userinfo": 400,
    "bad_host": 400,
    "smuggling": 400,
    "method": 405,
    "ip_literal": 403,
    "bad_port": 403,
    "host_not_allowed": 403,
    "address_refused": 403,
    "header_too_large": 431,
    "timeout": 504,
    "resolve_failed": 502,
    "connect_failed": 502,
    "cap_connections": 429,
    "busy": 503,
}


@dataclass(frozen=True)
class ProxyLimits:
    """The budgets and timeouts of one install phase (seconds and bytes)."""

    max_download: int = 256 * 1024 * 1024
    max_upload: int = 4 * 1024 * 1024
    max_connections: int = 256
    max_active: int = 16
    max_head: int = 8192
    head_timeout: float = 10.0
    resolve_timeout: float = 10.0
    connect_timeout: float = 10.0
    idle_timeout: float = 60.0
    tunnel_timeout: float = 600.0


@dataclass(frozen=True)
class UnsafeTestHooks:
    """Test only: reach an allowed name at a local server. ``resolve`` replaces the resolver,
    ``address_ok`` the public-address test, ``port`` maps the allowed port to the real one."""

    resolve: Callable[[str, int, float], list[str]] | None = None
    address_ok: Callable[[str], bool] | None = None
    port: Callable[[int], int] | None = None


# -- the request grammar ---------------------------------------------------------------------------


def parse_head(head: bytes) -> str:
    """The authority (``host:port`` text) of a well-formed ``CONNECT`` head, else ``Refused``."""
    if not head.endswith(b"\r\n\r\n"):
        raise Refused("malformed")
    for byte in head:
        if byte >= 0x7F or (byte < 0x20 and byte not in (0x0D, 0x0A)):
            raise Refused("malformed")  # control, DEL, non-ASCII (tab included)
    body = head[:-4]
    if b"\n" in body.replace(b"\r\n", b"") or b"\r" in body.replace(b"\r\n", b""):
        raise Refused("malformed")  # a bare LF or CR
    lines = body.split(b"\r\n")
    first = lines[0]
    found = _REQUEST.fullmatch(first)
    if found is None:
        if first.split(b" ", 1)[0].isalpha() and not first.startswith(b"CONNECT"):
            raise Refused("method")
        raise Refused("malformed")
    if len(lines) - 1 > MAX_HEADERS:
        raise Refused("header_too_large")
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep or _TOKEN.fullmatch(name) is None:  # also refuses a folded line and a space
            raise Refused("malformed")
        if _VALUE.fullmatch(value.strip(b" ")) is None:
            raise Refused("malformed")
        if name.lower() in (b"content-length", b"transfer-encoding"):
            raise Refused("smuggling")
    return found.group(1).decode("ascii")


def answer(status: int) -> bytes:
    """A fixed response; no request text ever goes into it."""
    return (
        f"HTTP/1.1 {status} {_STATUS[status]}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    ).encode("ascii")


# -- the ledger ------------------------------------------------------------------------------------


def _label(text: str) -> str:
    """A host for the report: only a well-formed name, else ``invalid``."""
    try:
        return normalize_host(text)
    except Refused:
        return "invalid"


@dataclass
class Ledger:
    """Counters and events of one phase; thread-safe."""

    limits: ProxyLimits
    lock: threading.Lock = field(default_factory=threading.Lock)
    connections: int = 0
    denied: int = 0
    up: int = 0
    down: int = 0
    limit_hit: str | None = None
    events: dict[tuple[str, int, str, str | None], list[int]] = field(default_factory=dict)
    dropped: int = 0

    def admit(self) -> bool:
        """Count one more connection against the budget."""
        with self.lock:
            if self.connections >= self.limits.max_connections:
                self.limit_hit = self.limit_hit or "connections"
                return False
            self.connections += 1
            return True

    def record(
        self, host: str, port: int, verdict: str, reason: str | None, up: int = 0, down: int = 0
    ) -> None:
        key = (host, port, verdict, reason)
        with self.lock:
            if verdict == "denied":
                self.denied += 1
            entry = self.events.get(key)
            if entry is None:
                if len(self.events) >= MAX_EVENTS:
                    self.dropped += 1
                    return
                entry = self.events[key] = [0, 0, 0]
            entry[0] += 1
            entry[1] += up
            entry[2] += down

    def reserve_up(self, n: int) -> int:
        with self.lock:
            if self.up + n > self.limits.max_upload:
                self.limit_hit = self.limit_hit or "upload"
                return 0
            self.up += n
            return n

    def reserve_down(self, n: int) -> int:
        with self.lock:
            if self.down + n > self.limits.max_download:
                self.limit_hit = self.limit_hit or "download"
                return 0
            self.down += n
            return n

    def report(self) -> dict[str, Any]:
        with self.lock:
            events = [
                {
                    "host": host,
                    "port": port,
                    "verdict": verdict,
                    "reason": reason,
                    "count": counts[0],
                    "bytes_up": counts[1],
                    "bytes_down": counts[2],
                }
                for (host, port, verdict, reason), counts in sorted(
                    self.events.items(),
                    key=lambda item: (item[0][0], item[0][1], item[0][2], item[0][3] or ""),
                )
            ]
            return {
                "connections": self.connections,
                "denied": self.denied,
                "bytes_up": self.up,
                "bytes_down": self.down,
                "limit_hit": self.limit_hit,
                "events": events,
                "events_dropped": self.dropped,
            }


# -- the proxy -------------------------------------------------------------------------------------


class Proxy:
    """One install phase's proxy. ``directory`` is a private directory (0700, ours) the caller made
    and removes; the socket ``proxy.sock`` is made in it by ``start`` and removed by ``close``."""

    def __init__(
        self,
        directory: Path,
        hosts: Sequence[str],
        limits: ProxyLimits | None = None,
        *,
        test_hooks: UnsafeTestHooks | None = None,
        resolver: Callable[[str, int, float], list[str]] | None = None,
    ) -> None:
        self.directory = directory
        self.allow = frozenset(normalize_host(h) for h in hosts)
        self.limits = limits or ProxyLimits()
        self.ledger = Ledger(self.limits)
        self._hooks = test_hooks
        base = resolver or netgateway.Resolver()
        hooked = test_hooks.resolve if test_hooks is not None else None
        self._resolve = hooked or base
        self._stop = threading.Event()
        self._server: netgateway.Server | None = None
        self._dir_fd = -1

    @property
    def socket_path(self) -> Path:
        return self.directory / SOCKET_NAME

    def start(self) -> None:
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
                raise PermissionError("the proxy directory is not private")
            listener = netgateway.listen_unix(fd, SOCKET_NAME)
        except BaseException:
            os.close(fd)
            raise
        self._dir_fd = fd
        self._server = netgateway.Server(
            listener,
            self.handle,
            lambda conn: self._busy(conn),
            max_active=self.limits.max_active,
        )
        self._server.start()

    def close(self) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.close()
        if self._dir_fd >= 0:
            try:
                os.unlink(SOCKET_NAME, dir_fd=self._dir_fd)
            except OSError:
                pass
            os.close(self._dir_fd)
            self._dir_fd = -1

    def report(self) -> dict[str, Any]:
        return self.ledger.report()

    # -- one connection

    def _busy(self, conn: Any) -> None:
        self.ledger.record("invalid", 0, "denied", "busy")
        self._send(conn, 503)

    @staticmethod
    def _send(conn: Any, status: int) -> None:
        try:
            conn.settimeout(2.0)
            conn.sendall(answer(status))
        except OSError:
            pass

    def _deny(self, conn: Any, host: str, port: int, code: str) -> None:
        self.ledger.record(host, port, "denied", code)
        self._send(conn, _REFUSAL_STATUS[code])

    def handle(self, conn: Any) -> None:
        lim = self.limits
        if not self.ledger.admit():
            self._deny(conn, "invalid", 0, "cap_connections")
            return
        try:
            head, extra = netgateway.read_head(conn, lim.max_head, lim.head_timeout)
        except NetError as err:
            self._deny(conn, "invalid", 0, err.code)
            return
        if extra:  # a client must wait for the 200: nothing may follow the head
            self._deny(conn, "invalid", 0, "malformed")
            return
        text: str | None = None
        try:
            text = parse_head(head)
            host, port = parse_authority(text, ALLOWED_PORT)
        except Refused as refused:
            shown = text.rpartition(":")[0] if text is not None else ""
            self._deny(conn, _label(shown), _port_of(text), refused.code)
            return
        if host not in self.allow:
            self._deny(conn, _label(host), port, "host_not_allowed")
            return
        upstream = self._open(conn, host, port)
        if upstream is None:
            return
        # Best effort: a client must wait for the 200. Bytes that arrive between this check and
        # the 200 are relayed, to the already judged host only, so this is not a security boundary.
        try:
            early = netgateway.has_pending_bytes(conn)
        except Exception:  # whatever went wrong, refuse and release the upstream
            early = True
        if early:
            upstream.close()
            self._deny(conn, host, port, "malformed")
            return
        try:
            conn.settimeout(2.0)
            conn.sendall(ESTABLISHED)
        except OSError:
            upstream.close()
            self.ledger.record(host, port, "allowed", None)
            return
        try:
            done = netgateway.relay(
                conn,
                upstream,
                reserve_up=self.ledger.reserve_up,
                reserve_down=self.ledger.reserve_down,
                idle=lim.idle_timeout,
                total=lim.tunnel_timeout,
                stop=self._stop,
            )
        finally:
            upstream.close()
        self.ledger.record(host, port, "allowed", None, done.up, done.down)

    def _open(self, conn: Any, host: str, port: int) -> Any | None:
        """Resolve ``host`` once, require every address public, connect to a verified address."""
        lim = self.limits
        ok = self._hooks.address_ok if self._hooks and self._hooks.address_ok else address_is_public
        try:
            addresses = self._resolve(host, port, lim.resolve_timeout)
        except NetError as err:
            self._deny(conn, host, port, err.code if err.code != "busy" else "resolve_failed")
            return None
        if not addresses or not all(ok(a) for a in addresses):
            self._deny(conn, host, port, "address_refused")
            return None
        real = self._hooks.port(port) if self._hooks and self._hooks.port else port
        end = time.monotonic() + lim.connect_timeout
        last = "connect_failed"
        for address in addresses:
            left = end - time.monotonic()
            if left <= 0:
                last = "timeout"
                break
            try:
                return netgateway.connect(address, real, left)
            except NetError as err:
                last = err.code
        self._deny(conn, host, port, last)
        return None


def _port_of(text: str | None) -> int:
    if text is None:
        return 0
    port = text.rpartition(":")[2]
    if not (port.isascii() and port.isdigit() and len(port) <= 5):  # never int() a long run
        return 0
    return int(port) if 0 < int(port) <= 65535 else 0


__all__ = [
    "ALLOWED_PORT",
    "SOCKET_NAME",
    "Ledger",
    "Proxy",
    "ProxyLimits",
    "UnsafeTestHooks",
    "answer",
    "parse_head",
]
