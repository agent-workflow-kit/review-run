"""The network half of the gateway (design D-55): every socket the install phase's proxy touches.

``gateway.py`` is the one place that starts processes; this module is the one place that opens
sockets (``tests/test_import_boundary.py`` lists both). It holds no policy: the allow list, the
address checks and the request grammar are ``hostnames`` and ``installproxy``, which hand it
already-checked values. Everything here is blocking sockets with explicit timeouts and thread
per connection with a hard cap, in the standard library only.

* ``listen_unix`` binds a socket in a private directory the caller made (mode 0700), through the
  directory's descriptor (so a long path never overflows ``sun_path``), mode 0600.
* ``Server`` accepts on it, refuses a peer whose uid is not ours (``SO_PEERCRED``), caps the
  threads, and ends every connection on ``close``.
* ``read_head`` reads up to the end of a request head under a size and a time cap.
* ``resolve`` runs ``getaddrinfo`` in a helper thread so that a slow resolver cannot hold the
  connection past its deadline (the helper holds its slot until the call returns).
* ``connect`` connects to an address that was already checked and is never resolved again; it
  compares the peer it got with the address it asked for.
* ``relay`` copies bytes both ways with an idle and a total timeout and byte budgets.
"""

from __future__ import annotations

import errno
import os
import selectors
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

TERMINATOR: Final = b"\r\n\r\n"
CHUNK: Final = 16 * 1024
FORWARDER_NAME: Final = "forward_program.py"
#: How long the accept loop waits after an error that may pass (no descriptors left, ...).
ACCEPT_BACKOFF: Final = 0.05


class NetError(Exception):
    """A network step failed; ``code`` is a closed word of ``hostnames.REASONS``."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def forwarder_source() -> bytes:
    """The text of the program that runs inside the sandbox (``forward_program.py``): read here
    because only the gateway names it."""
    return (Path(__file__).with_name(FORWARDER_NAME)).read_bytes()


# -- the listener ----------------------------------------------------------------------------------


def listen_unix(dir_fd: int, name: str, backlog: int = 32) -> socket.socket:
    """A listening ``AF_UNIX`` stream socket called ``name`` in the directory ``dir_fd``."""
    if "/" in name or not name:
        raise ValueError("a plain file name")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(f"/proc/self/fd/{dir_fd}/{name}")
        os.chmod(name, 0o600, dir_fd=dir_fd)
        sock.listen(backlog)
    except BaseException:
        sock.close()
        raise
    return sock


def peer_uid(conn: socket.socket) -> int | None:
    """The uid of the process on the other end of a unix socket (Linux ``SO_PEERCRED``); None
    where the option does not exist or cannot be read (the caller then refuses the peer)."""
    import struct

    option = getattr(socket, "SO_PEERCRED", None)
    if option is None:
        return None
    try:
        raw = conn.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i"))
        return struct.unpack("3i", raw)[1]
    except OSError:
        return None


class Server:
    """Accept loop on ``listener``; ``handler(conn)`` runs in a thread per connection, at most
    ``max_active`` at once (the next one is handed to ``on_busy`` and closed). A connection from
    another uid is closed unread. ``close`` stops the loop, shuts every live connection and joins
    the threads for at most ``join_timeout`` seconds."""

    def __init__(
        self,
        listener: socket.socket,
        handler: Callable[[socket.socket], None],
        on_busy: Callable[[socket.socket], None],
        *,
        max_active: int,
        uid: int | None = None,
    ) -> None:
        self._listener = listener
        self._handler = handler
        self._on_busy = on_busy
        self._max = max_active
        self._uid = os.getuid() if uid is None else uid
        self._lock = threading.Lock()
        self._live: dict[int, socket.socket] = {}
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._loop = threading.Thread(target=self._accept_loop, name="install-proxy", daemon=True)
        listener.settimeout(0.2)

    def start(self) -> None:
        self._loop.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError as err:
                if self._stop.is_set() or err.errno == errno.EBADF or self._listener.fileno() < 0:
                    return  # closed: the phase is over
                # no descriptors or memory left, an aborted connection, ...: it may pass; one
                # failure must not end the listener for the rest of the phase
                self._stop.wait(ACCEPT_BACKOFF)
                continue
            if self._stop.is_set() or peer_uid(conn) != self._uid:
                _close(conn)
                continue
            key = conn.fileno()
            with self._lock:
                busy = len(self._live) >= self._max
                if not busy:
                    self._live[key] = conn
            if busy:
                try:
                    self._on_busy(conn)
                finally:
                    _close(conn)
                continue
            thread = threading.Thread(target=self._run, args=(conn,), daemon=True)
            with self._lock:
                self._threads = [t for t in self._threads if t.is_alive()]
                self._threads.append(thread)
            try:
                thread.start()
            except (RuntimeError, OSError):  # no thread to be had: refuse this one, go on
                with self._lock:
                    self._live.pop(key, None)
                    if thread in self._threads:
                        self._threads.remove(thread)
                _close(conn)
                self._stop.wait(ACCEPT_BACKOFF)

    def _run(self, conn: socket.socket) -> None:
        key = conn.fileno()
        try:
            self._handler(conn)
        except Exception:  # noqa: BLE001 - a handler bug ends its connection, never the server
            pass
        finally:
            with self._lock:
                self._live.pop(key, None)
            _close(conn)

    def close(self, join_timeout: float = 3.0) -> None:
        self._stop.set()
        _close(self._listener)
        with self._lock:
            live = list(self._live.values())
            threads = list(self._threads)
        for conn in live:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        end = time.monotonic() + join_timeout
        for thread in [self._loop, *threads]:
            thread.join(max(0.0, end - time.monotonic()))

    def active(self) -> int:
        with self._lock:
            return len(self._live)


def _close(sock: socket.socket) -> None:
    try:
        sock.close()
    except OSError:
        pass


# -- reading a head --------------------------------------------------------------------------------


def read_head(
    conn: socket.socket,
    max_bytes: int,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[bytes, bytes]:
    """``(head, extra)``: the bytes up to and including the first blank line, and whatever came
    after it in the same reads. ``NetError('header_too_large')`` past ``max_bytes`` without a
    blank line, ``'timeout'`` after ``timeout`` seconds in all (a client that sends one byte at
    a time gets no more time), ``'malformed'`` when the peer closes first."""
    end = clock() + timeout
    buf = b""
    while True:
        at = buf.find(TERMINATOR)
        if at != -1:
            if at + len(TERMINATOR) > max_bytes:
                raise NetError("header_too_large")
            return buf[: at + len(TERMINATOR)], buf[at + len(TERMINATOR) :]
        if len(buf) >= max_bytes:
            raise NetError("header_too_large")
        left = end - clock()
        if left <= 0:
            raise NetError("timeout")
        conn.settimeout(left)
        try:
            block = conn.recv(min(2048, max_bytes - len(buf) + len(TERMINATOR)))
        except TimeoutError:
            raise NetError("timeout") from None
        except OSError:
            raise NetError("malformed") from None
        if not block:
            raise NetError("malformed")
        buf += block


def _ready(conn: socket.socket, events: int, timeout: float) -> bool:
    """Whether ``conn`` is ready for ``events`` within ``timeout`` seconds. Unlike
    ``select.select`` this works for any descriptor number."""
    with selectors.DefaultSelector() as sel:
        sel.register(conn, events)
        return bool(sel.select(timeout))


def has_pending_bytes(conn: socket.socket) -> bool:
    """Whether the peer has already sent data that nobody read (never blocks, never consumes).
    When that cannot be told the answer is ``True``: the caller refuses."""
    try:
        if not _ready(conn, selectors.EVENT_READ, 0):
            return False
        conn.settimeout(0.0)  # a read that would wait raises instead
        return len(conn.recv(1, socket.MSG_PEEK)) > 0
    except (OSError, ValueError):  # cannot tell (a reset, a bad descriptor): fail closed
        return True


# -- resolving and connecting ----------------------------------------------------------------------


class Resolver:
    """``getaddrinfo`` for TCP in a helper thread, at most ``slots`` at a time (a slot is held
    until the call returns, even when the caller gave up)."""

    def __init__(
        self,
        slots: int = 8,
        call: Callable[..., list[tuple[object, ...]]] | None = None,
    ) -> None:
        self._slots = threading.BoundedSemaphore(slots)
        self._call = socket.getaddrinfo if call is None else call

    def __call__(self, host: str, port: int, timeout: float) -> list[str]:
        if not self._slots.acquire(blocking=False):
            raise NetError("busy")
        box: list[object] = []
        done = threading.Event()

        def work() -> None:
            try:
                infos = self._call(host, port, type=socket.SOCK_STREAM)
                box.append([str(info[4][0]) for info in infos])  # pyright: ignore[reportIndexIssue]
            except BaseException as exc:  # noqa: BLE001 - whatever it was, the caller must hear it
                box.append(exc)
            finally:
                self._slots.release()
                done.set()

        threading.Thread(target=work, daemon=True).start()
        if not done.wait(timeout):
            raise NetError("timeout")
        result = box[0] if box else None
        if isinstance(result, list) and result:
            seen: list[str] = []
            for address in result:  # pyright: ignore[reportUnknownVariableType]
                if address not in seen:
                    seen.append(address)  # pyright: ignore[reportUnknownArgumentType]
            return seen
        raise NetError("resolve_failed")


def connect(address: str, port: int, timeout: float) -> socket.socket:
    """A TCP connection to exactly ``address`` (a checked IP text, never a name)."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect((address, port))
        peer = sock.getpeername()[0]
        if peer.split("%")[0] != address.split("%")[0]:
            raise OSError("peer differs")
    except TimeoutError:
        sock.close()
        raise NetError("timeout") from None
    except OSError:
        sock.close()
        raise NetError("connect_failed") from None
    return sock


# -- copying ---------------------------------------------------------------------------------------


@dataclass
class Relayed:
    up: int = 0  # client to upstream
    down: int = 0  # upstream to client
    ended: str = "eof"  # eof | idle | total | cap_up | cap_down | error | stop


def relay(
    client: socket.socket,
    upstream: socket.socket,
    *,
    reserve_up: Callable[[int], int],
    reserve_down: Callable[[int], int],
    idle: float,
    total: float,
    stop: threading.Event,
    clock: Callable[[], float] = time.monotonic,
) -> Relayed:
    """Copy both ways until both sides ended or a limit hit. ``reserve_up(n)`` and
    ``reserve_down(n)`` return how many of ``n`` bytes may still be sent in that direction
    (the run's budget; 0 ends the tunnel with ``cap_up`` or ``cap_down``)."""
    out = Relayed()
    began = clock()
    last = began
    sel = selectors.DefaultSelector()
    client.setblocking(False)
    upstream.setblocking(False)
    open_dirs = {client: upstream, upstream: client}
    sel.register(client, selectors.EVENT_READ)
    sel.register(upstream, selectors.EVENT_READ)

    def send_all(dest: socket.socket, data: bytes) -> bool:
        view = memoryview(data)
        while view:
            try:
                sent = dest.send(view)
                view = view[sent:]
            except BlockingIOError:
                left = idle - (clock() - last)
                if left <= 0 or stop.is_set():
                    return False
                try:
                    _ready(dest, selectors.EVENT_WRITE, min(left, 1.0))
                except (OSError, ValueError):
                    return False
            except OSError:
                return False
        return True

    try:
        while open_dirs:
            if stop.is_set():
                out.ended = "stop"
                break
            now = clock()
            if now - began >= total:
                out.ended = "total"
                break
            if now - last >= idle:
                out.ended = "idle"
                break
            events = sel.select(min(0.5, idle - (now - last), total - (now - began)))
            for key, _ in events:
                src = key.fileobj
                assert isinstance(src, socket.socket)
                dest = open_dirs[src]
                try:
                    data = src.recv(CHUNK)
                except BlockingIOError:
                    continue
                except OSError:
                    out.ended = "error"
                    open_dirs.clear()
                    break
                if not data:
                    sel.unregister(src)
                    del open_dirs[src]
                    try:
                        dest.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    continue
                uplink = src is client
                allowed = (reserve_up if uplink else reserve_down)(len(data))
                if allowed < len(data):
                    out.ended = "cap_up" if uplink else "cap_down"
                    open_dirs.clear()
                    break
                last = clock()
                if not send_all(dest, data):
                    out.ended = "error"
                    open_dirs.clear()
                    break
                if uplink:
                    out.up += len(data)
                else:
                    out.down += len(data)
    finally:
        sel.close()
    return out
