"""The install phase (interface.md, Code run, step 3a; design D-55): ``install_command`` runs in the
throwaway, in a sandbox of its own, BEFORE the code run's command.

What it shares with the command is the throwaway directory and nothing else: it is a separate
``bwrap`` call (new pid, user, ipc, uts and network namespaces, the same seccomp filter, the same
read-only system binds and ``ro_binds``, a fresh empty ``HOME`` and ``/tmp``), it ends before the
command starts, and with it end every process and descriptor it had; the command's ``bwrap`` call
has no proxy socket and no proxy variables. The command's own phase is not changed.

The install phase's only way out is the filtered proxy of ``installproxy`` (when
``install_allow_hosts`` is not empty): ``--unshare-net`` stays, the proxy listens on a unix socket
in a private directory outside the sandbox, the socket is bind-mounted read-only to
``/rr/proxy.sock`` and a review-run program (the forwarder, run by the same ``bwrap`` call
before the command, never trusted) listens on ``127.0.0.1:3128`` inside the network namespace and
forwards to it. ``HTTPS_PROXY`` and friends point at that port. With no hosts there is no proxy,
no forwarder and no socket: the phase runs like the command, offline.

A refused or failed *start* (no sandbox of the right kind, no ``prlimit``, no ``python3`` for the
forwarder, a proxy that cannot listen, a ``bwrap`` that fails before the command) skips the whole
code run with an existing closed reason. A command that ran and failed (non-zero exit, a signal,
a timeout, a cap) is a result: it is recorded in ``install-run.json`` and the code run goes on.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import codeexec, gateway, netgateway, sandbox
from .coderun import RunContext, run_ok
from .durations import DurationError, parse_duration
from .errors import ReviewRunError
from .fsmodes import write_private_file
from .installproxy import Proxy, ProxyLimits
from .sandbox import SandboxPlan

INSTALL_RUN_NAME: Final = "install-run.json"
INSTALL_TEXT_NAME: Final = "install-run.txt"
FORWARD_PORT: Final = 3128
FORWARD_PATH: Final = "/rr/forward.py"
SOCKET_PATH: Final = "/rr/proxy.sock"
PYTHON_PATHS: Final = ("/usr/bin/python3", "/bin/python3")
DEFAULT_TIMEOUT: Final = 120.0
DEFAULT_MAX_OUTPUT: Final = 256 * 1024
DEFAULT_MAX_DOWNLOAD: Final = 256 * 1024 * 1024
DEFAULT_MAX_UPLOAD: Final = 4 * 1024 * 1024
KEYS: Final = frozenset(
    {
        "status", "reason", "exit_code", "signal", "timed_out", "truncated", "bytes",
        "duration_ms", "output_sha256", "network", "allow_hosts", "proxy",
    }
)  # fmt: skip
PROXY_VARIABLES: Final = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
)  # fmt: skip

ProxyFactory = Callable[..., Proxy]


@dataclass(frozen=True)
class InstallOutcome:
    """``kind`` is ``ran`` or ``skipped`` (``reason`` then names why the code run is skipped);
    ``ok`` is true for a command that exited 0 within its limits."""

    kind: str
    reason: str | None = None
    ok: bool = False
    network: str = "none"
    hosts: tuple[str, ...] = ()


def skipped(reason: str) -> InstallOutcome:
    return InstallOutcome("skipped", reason)


def skipped_doc(reason: str, hosts: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "status": "skipped",
        "reason": reason,
        "exit_code": None,
        "signal": None,
        "timed_out": False,
        "truncated": False,
        "bytes": None,
        "duration_ms": None,
        "output_sha256": None,
        "network": "proxy" if hosts else "none",
        "allow_hosts": list(hosts),
        "proxy": None,
    }


def write_install_file(run_dir: Path, doc: Mapping[str, Any]) -> None:
    """``install-run.json`` (0600, atomic, sorted, ASCII). A document with another key is a bug
    of this tool: ``internal``, never written."""
    if not isinstance(doc, Mapping) or set(doc) != KEYS:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ReviewRunError("internal", "install-run.json would not match its schema")
    data = json.dumps(dict(doc), sort_keys=True, ensure_ascii=True).encode("ascii") + b"\n"
    write_private_file(run_dir / INSTALL_RUN_NAME, data)


def _limits(config: Mapping[str, Any]) -> codeexec.Limits:
    timeout = DEFAULT_TIMEOUT
    raw = config.get("install_timeout")
    if isinstance(raw, str):
        try:
            seconds = parse_duration(raw, positive=True).total_seconds()
            timeout = seconds if seconds > 0 else DEFAULT_TIMEOUT
        except DurationError:
            pass
    base = codeexec.limits_of(config)
    return dataclasses.replace(
        base,
        timeout=timeout,
        max_output_bytes=min(
            _number(config, "install_max_output_bytes", DEFAULT_MAX_OUTPUT),
            codeexec.MAX_OUTPUT_CEILING,
        ),
    )


def _number(config: Mapping[str, Any], key: str, default: int) -> int:
    value = config.get(key)
    ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
    return value if ok else default  # pyright: ignore[reportReturnType]


def _hosts(config: Mapping[str, Any]) -> tuple[str, ...]:
    raw = config.get("install_allow_hosts") or []
    return tuple(h for h in raw if isinstance(h, str))


def _python() -> str | None:
    for path in PYTHON_PATHS:
        if os.path.exists(path):
            return path
    return None


def host_python() -> str | None:
    """The host ``python3`` the forwarder runs with, or None (``validate`` warns about it)."""
    return _python()


def proxy_env(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` with the proxy variables (a loopback port, never an address outside the sandbox)."""
    out = dict(env)
    for name in PROXY_VARIABLES:
        out[name] = f"http://127.0.0.1:{FORWARD_PORT}"
    return out


def entry_command(python: str, command: list[str]) -> list[str]:
    """What runs in the sandbox with a proxy: the forwarder program, then the command."""
    return [python, "-I", "-S", FORWARD_PATH, str(FORWARD_PORT), SOCKET_PATH, "--", *command]


def _program_fd() -> int:
    """A pipe holding the forwarder's text (``--ro-bind-data`` reads it to EOF at setup); no file
    on any file system."""
    data = netgateway.forwarder_source()
    read, write = os.pipe()
    try:
        os.write(write, data)  # well under the pipe buffer
    finally:
        os.close(write)
    return read


def run_install(
    ctx: RunContext,
    *,
    proxy_factory: ProxyFactory | None = None,
) -> InstallOutcome:
    """Run ``install_command`` and write ``install-run.json`` and ``install-run.txt``.

    ``proxy_factory`` replaces ``Proxy`` in tests only (production never passes it)."""
    config = ctx.config
    command = config.get("install_command")
    hosts = _hosts(config)
    network = "proxy" if hosts else "none"

    def finish_skip(reason: str) -> InstallOutcome:
        write_install_file(ctx.run_dir, skipped_doc(reason, hosts))
        return skipped(reason)

    main = ctx.sandbox
    if (
        not isinstance(command, list)
        or main is None
        or main.argv is None
        or main.decision.mechanism != "bwrap"
        or main.decision.mode != "required"
    ):
        # never without the sandbox: there is no proxy path outside it (D-55)
        return finish_skip("sandbox_unsupported" if main is not None else "sandbox_unavailable")
    wrapper = codeexec.limit_wrapper()
    if wrapper is None:
        return finish_skip("sandbox_unavailable")
    limits = _limits(config)
    base = codeexec._free(main.workdir)  # pyright: ignore[reportPrivateUsage]
    if base is None:
        return finish_skip("throwaway_failed")

    proxy: Proxy | None = None
    proxy_dir: Path | None = None
    program_fd = -1
    out_fd = status_r = status_w = -1
    try:
        extra_flags: list[str] = []
        extra_fds: list[int] = []
        argv_command = [str(c) for c in command]
        if hosts:
            python = _python()
            if python is None:
                ctx.log(
                    "sandbox_unavailable",
                    "install phase skipped: no python3 on the host (the forwarder needs it)",
                )
                return finish_skip("sandbox_unavailable")
            proxy_dir = Path(tempfile.mkdtemp(prefix=".rr-proxy-", dir=ctx.run_dir))
            proxy_limits = ProxyLimits(
                max_download=_number(config, "install_max_download_bytes", DEFAULT_MAX_DOWNLOAD),
                max_upload=_number(config, "install_max_upload_bytes", DEFAULT_MAX_UPLOAD),
                tunnel_timeout=min(600.0, limits.timeout),
            )
            proxy = (proxy_factory or Proxy)(proxy_dir, hosts, proxy_limits)
            try:
                proxy.start()
                program_fd = _program_fd()
            except (OSError, ValueError):
                ctx.log(
                    "sandbox_unavailable",
                    "install phase skipped: the filtered proxy could not start listening",
                )
                return finish_skip("sandbox_unavailable")
            extra_flags = [
                "--ro-bind-data", str(program_fd), FORWARD_PATH,
                "--ro-bind", str(proxy.socket_path), SOCKET_PATH,
            ]  # fmt: skip
            extra_fds = [program_fd]
            argv_command = entry_command(python, argv_command)
        install_config = {**config, "command": argv_command, "env_allow": []}
        mode = main.decision
        with sandbox.prepare(
            install_config,
            main.workdir,
            probe_fn=lambda: sandbox.Probe("ok", mode.bwrap, mechanism="bwrap"),
            host_env=ctx.host_env,
            extra_flags=extra_flags,
            extra_fds=extra_fds,
        ) as plan:
            return _run_planned(
                ctx, plan, wrapper, limits, base, hosts, network, proxy, proxy_dir is not None
            )
    except sandbox.SandboxSkip as skip:
        return finish_skip(skip.reason)
    finally:
        if proxy is not None:
            proxy.close()
        if program_fd >= 0:
            os.close(program_fd)
        if proxy_dir is not None:
            shutil.rmtree(proxy_dir, ignore_errors=True)
        for fd in (out_fd, status_r, status_w):
            if fd >= 0:
                os.close(fd)


def _run_planned(
    ctx: RunContext,
    plan: SandboxPlan,
    wrapper: tuple[str, ...],
    limits: codeexec.Limits,
    base: tuple[int, int],
    hosts: tuple[str, ...],
    network: str,
    proxy: Proxy | None,
    proxied: bool,
) -> InstallOutcome:
    """Start the sandboxed install command, watch it, record the result."""
    host = os.environ if ctx.host_env is None else ctx.host_env
    values = list(host.values())
    env = proxy_env(plan.env) if proxied else dict(plan.env)
    out_fd = codeexec._open_output(ctx.run_dir)  # pyright: ignore[reportPrivateUsage]
    status_r, status_w = os.pipe()
    os.set_blocking(status_r, False)

    def start() -> gateway.CommandHandle:
        nonlocal status_w
        try:
            try:
                return gateway.start_command(
                    codeexec.sandboxed_argv(plan, status_w, wrapper),
                    env=env,
                    out_fd=out_fd,
                    pass_fds=(*plan.pass_fds, status_w),
                    grace=limits.grace,
                )
            except gateway.CommandUnsupported:
                raise ReviewRunError("internal", "the gateway cannot start a command") from None
            except (gateway.GatewayError, ValueError, OSError):
                raise _StartFailed from None
        finally:
            os.close(status_w)
            status_w = -1

    try:
        try:
            outcome = codeexec.monitor(
                start, out_fd, plan.workdir, limits, base=base, status_fd=status_r
            )
        except _StartFailed:
            return _skip(ctx, "sandbox_failed", hosts)
        if not outcome.started or outcome.exit is None:
            return _skip(ctx, "sandbox_failed", hosts)
        if not outcome.ran and outcome.stop_reason is None:
            return _skip(ctx, "sandbox_failed", hosts)
        raw = codeexec._read_output(  # pyright: ignore[reportPrivateUsage]
            out_fd,
            outcome.size,
            limits.max_output_bytes + codeexec._slack(values),  # pyright: ignore[reportPrivateUsage]
        )
        return _finish(ctx, limits, outcome, raw, values, hosts, network, proxy)
    finally:
        for fd in (out_fd, status_r, status_w):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


class _StartFailed(Exception):
    pass


def _skip(ctx: RunContext, reason: str, hosts: tuple[str, ...]) -> InstallOutcome:
    write_install_file(ctx.run_dir, skipped_doc(reason, hosts))
    return skipped(reason)


def _finish(
    ctx: RunContext,
    limits: codeexec.Limits,
    outcome: codeexec.Outcome,
    raw: bytes,
    values: list[str],
    hosts: tuple[str, ...],
    network: str,
    proxy: Proxy | None,
) -> InstallOutcome:
    assert outcome.exit is not None
    cap = limits.max_output_bytes
    exit_code = outcome.exit.code
    sig = None if outcome.exit.signal is None else codeexec.signal_name(outcome.exit.signal)
    timed_out = outcome.stop_reason == "timeout"
    text, cut = codeexec._stored(raw, cap, values)  # pyright: ignore[reportPrivateUsage]
    truncated = outcome.size > cap or cut
    if proxy is not None:
        proxy.close()  # ends the tunnels the command left open and records them, then report
    report = proxy.report() if proxy is not None else None
    # the proxy's cap ends a tunnel, not the command: the command's own result stands
    ok = outcome.exit.incomplete is None and run_ok(exit_code, sig, timed_out)
    doc: dict[str, Any] = {
        "status": "ok" if ok else "failed",
        "reason": None,
        "exit_code": exit_code,
        "signal": sig,
        "timed_out": timed_out,
        "truncated": truncated,
        "bytes": min(len(raw), cap),
        "duration_ms": outcome.duration_ms,
        "output_sha256": hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest(),
        "network": network,
        "allow_hosts": list(hosts),
        "proxy": report,
    }
    write_private_file(ctx.run_dir / INSTALL_TEXT_NAME, text.encode("utf-8", "surrogatepass"))
    write_install_file(ctx.run_dir, doc)
    return InstallOutcome("ran", None, ok, network, hosts)


__all__ = [
    "INSTALL_RUN_NAME",
    "InstallOutcome",
    "run_install",
    "skipped_doc",
    "write_install_file",
]
