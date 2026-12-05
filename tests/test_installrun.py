"""The install phase's records and refusals (design D-55): ``install-run.json`` and the audit
record against their schemas, and the cases ``run_install`` refuses before any process starts."""

from __future__ import annotations

import ast
import hashlib
import json
import socket
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from review_run import codeexec, gateway, installrun, sandbox
from review_run.audit import Caller, make_audit_record
from review_run.coderun import RunContext
from review_run.errors import ReviewRunError
from review_run.installproxy import Proxy, ProxyLimits
from tests.conftest import validate_against
from tests.test_installproxy import Upstream, head, to_local

SRC = Path(__file__).resolve().parent.parent / "src" / "review_run"
SHA = "a" * 64


def ran_doc() -> dict[str, Any]:
    return {
        "status": "ok",
        "reason": None,
        "exit_code": 0,
        "signal": None,
        "timed_out": False,
        "truncated": False,
        "bytes": 12,
        "duration_ms": 30,
        "output_sha256": SHA,
        "network": "proxy",
        "allow_hosts": ["pypi.org"],
        "proxy": {
            "connections": 2,
            "denied": 1,
            "bytes_up": 10,
            "bytes_down": 99,
            "limit_hit": None,
            "events": [
                {
                    "host": "pypi.org",
                    "port": 443,
                    "verdict": "allowed",
                    "reason": None,
                    "count": 1,
                    "bytes_up": 10,
                    "bytes_down": 99,
                },
                {
                    "host": "invalid",
                    "port": 0,
                    "verdict": "denied",
                    "reason": "malformed",
                    "count": 1,
                    "bytes_up": 0,
                    "bytes_down": 0,
                },
            ],
            "events_dropped": 0,
        },
    }


def test_a_ran_document_matches_the_schema() -> None:
    validate_against("install-run.json", ran_doc())


@pytest.mark.parametrize("reason", ["sandbox_unavailable", "sandbox_failed", "throwaway_failed"])
def test_a_skipped_document_matches_the_schema(reason: str) -> None:
    validate_against("install-run.json", installrun.skipped_doc(reason, ("pypi.org",)))
    validate_against("install-run.json", installrun.skipped_doc(reason))


def test_the_schema_is_closed_and_refuses_odd_hosts() -> None:
    doc = ran_doc()
    doc["extra"] = 1
    with pytest.raises(jsonschema.ValidationError):
        validate_against("install-run.json", doc)
    for host in ("EVIL.example", "a b", "x" * 300, "evil.example/path?token=1"):
        doc = ran_doc()
        doc["proxy"]["events"][0]["host"] = host
        with pytest.raises(jsonschema.ValidationError):
            validate_against("install-run.json", doc)
    doc = ran_doc()
    doc["proxy"]["events"][1]["reason"] = "anything the client wrote"
    with pytest.raises(jsonschema.ValidationError):
        validate_against("install-run.json", doc)


def test_the_writer_refuses_a_document_with_another_key(tmp_path: Path) -> None:
    doc = ran_doc()
    doc["note"] = "x"
    with pytest.raises(ReviewRunError):
        installrun.write_install_file(tmp_path, doc)
    assert not (tmp_path / installrun.INSTALL_RUN_NAME).exists()
    installrun.write_install_file(tmp_path, ran_doc())
    path = tmp_path / installrun.INSTALL_RUN_NAME
    assert (path.stat().st_mode & 0o777) == 0o600
    assert json.loads(path.read_text()) == ran_doc()


def test_a_real_proxy_report_matches_the_schema(tmp_path: Path) -> None:
    d = tmp_path / "px"
    d.mkdir(mode=0o700)
    proxy = Proxy(d, ["pypi.org"], ProxyLimits())
    proxy.ledger.record("pypi.org", 443, "allowed", None, 3, 4)
    proxy.ledger.record("invalid", 0, "denied", "malformed")
    doc = ran_doc()
    doc["proxy"] = proxy.report()
    validate_against("install-run.json", doc)


def test_the_install_audit_record_validates_and_matches_its_schema() -> None:
    caller = Caller("human:alice", "flag", False, (), ())
    inputs = {
        "throwaway_id": "wt-aaaaaaaa",
        "argv_sha256": SHA,
        "network": "proxy",
        "hosts_sha256": SHA,
    }
    for result in (
        {"status": "ok", "reason": None},
        {"status": "failed", "reason": None},
        {"status": "failed", "reason": "canceled"},
        {"status": "skipped", "reason": "sandbox_failed"},
    ):
        record = make_audit_record(
            "install_run", caller=caller, run_id="rr-aaaaaaaa", pr="github.com/o/r#1",
            inputs=inputs, result=result,
        )  # fmt: skip
        validate_against("audit.json", record)
    offline = {**inputs, "network": "none", "hosts_sha256": None}
    validate_against(
        "audit.json",
        make_audit_record(
            "install_run",
            caller=caller,
            run_id="rr-aaaaaaaa",
            pr="github.com/o/r#1",
            inputs=offline,
            result={"status": "ok", "reason": None},
        ),  # fmt: skip
    )
    for bad_inputs, bad_result in (
        ({**inputs, "network": "none"}, {"status": "ok", "reason": None}),  # hash with no proxy
        ({**inputs, "hosts_sha256": None}, {"status": "ok", "reason": None}),
        ({**inputs, "extra": 1}, {"status": "ok", "reason": None}),
        (inputs, {"status": "skipped", "reason": None}),
        (inputs, {"status": "ok", "reason": "sandbox_failed"}),
        (inputs, {"status": "skipped", "reason": "wtctl_missing"}),
    ):
        with pytest.raises(ValueError):
            make_audit_record(
                "install_run", caller=caller, run_id="rr-aaaaaaaa", pr="github.com/o/r#1",
                inputs=bad_inputs, result=bad_result,
            )  # fmt: skip


def plan_for(mode: str, argv: list[str] | None) -> sandbox.SandboxPlan:
    decision = sandbox.Decision(mode, sandboxed=argv is not None, bwrap="/usr/bin/bwrap")
    return sandbox.SandboxPlan(decision, "/x/wt-aaaaaaaa", ("true",), argv, {})


@pytest.mark.parametrize("mode", ["off", "preferred"])
def test_without_the_required_sandbox_nothing_runs_and_no_proxy_is_made(
    tmp_path: Path, mode: str
) -> None:
    """There is no proxy path outside the sandbox: a lowered or unsandboxed plan is refused."""
    made: list[int] = []
    cfg = {"install_command": ["pip", "install"], "install_allow_hosts": ["pypi.org"]}
    for plan in (plan_for(mode, None), plan_for(mode, ["/usr/bin/bwrap", "--", "true"]), None):
        ctx = RunContext(None, cfg, tmp_path, "run-1", plan)  # pyright: ignore[reportArgumentType]
        outcome = installrun.run_install(ctx, proxy_factory=lambda *a: made.append(1))  # type: ignore[arg-type,return-value]
        assert outcome.kind == "skipped"
        assert outcome.reason in ("sandbox_unsupported", "sandbox_unavailable")
    assert made == []
    assert json.loads((tmp_path / installrun.INSTALL_RUN_NAME).read_text())["status"] == "skipped"


def test_the_entry_command_and_proxy_variables() -> None:
    entry = installrun.entry_command("/usr/bin/python3", ["pip", "install"])
    assert entry == [
        "/usr/bin/python3", "-I", "-S", "/rr/forward.py", "3128", "/rr/proxy.sock", "--",
        "pip", "install",
    ]  # fmt: skip
    env = installrun.proxy_env({"PATH": "/bin"})
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://127.0.0.1:3128"
    assert env["PATH"] == "/bin"
    assert not any("@" in v for v in env.values())


def test_production_never_passes_a_proxy_factory_or_a_test_hook() -> None:
    """Only a test replaces the proxy: no call under ``src`` names ``proxy_factory``,
    ``test_hooks`` or ``resolver`` as a keyword."""
    for path in sorted(SRC.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                names = {k.arg for k in node.keywords}
                assert not names & {"proxy_factory", "test_hooks"}, path
                if path.name != "installproxy.py":
                    assert "resolver" not in names or path.name == "netgateway.py", path


def test_the_forwarder_is_a_gateway_program_with_only_the_standard_library() -> None:
    text = (SRC / "forward_program.py").read_text(encoding="utf-8")
    imported = {
        (n.names[0].name if isinstance(n, ast.Import) else n.module or "").split(".")[0]
        for n in ast.walk(ast.parse(text))
        if isinstance(n, ast.Import | ast.ImportFrom)
    }
    assert imported <= {"os", "socket", "sys", "threading"}
    assert hashlib.sha256(text.encode()).hexdigest()  # readable as text, never imported


# -- the report is taken after the proxy stopped -----------------------------------------------


def test_a_tunnel_still_open_when_the_command_ends_is_in_the_report(tmp_path: Path) -> None:
    """``install-run.json`` is written from a report taken after ``close``: a tunnel that the
    command left open is recorded with the bytes it moved, not dropped."""
    directory = tmp_path / "px"
    directory.mkdir(mode=0o700)
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    up = Upstream(echo=True)
    proxy = Proxy(directory, ["pypi.org"], test_hooks=to_local(up))
    proxy.start()
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(3)
    client.connect(str(proxy.socket_path))
    client.sendall(head())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += client.recv(1024)
    client.sendall(b"abcde")
    got = b""
    while len(got) < 5:
        got += client.recv(1024)
    ctx = RunContext(None, {}, run_dir, "run-1")  # pyright: ignore[reportArgumentType]
    outcome = codeexec.Outcome(True, True, gateway.CommandExit(code=0), None, 0, 5)
    try:
        installrun._finish(  # pyright: ignore[reportPrivateUsage]
            ctx, codeexec.Limits(), outcome, b"", [], ("pypi.org",), "proxy", proxy
        )
    finally:
        proxy.close()
        client.close()
        up.close()
    report = json.loads((run_dir / installrun.INSTALL_RUN_NAME).read_text())["proxy"]
    (event,) = report["events"]
    assert (event["host"], event["verdict"], event["count"]) == ("pypi.org", "allowed", 1)
    assert (event["bytes_up"], event["bytes_down"]) == (5, 5)
    assert (report["bytes_up"], report["bytes_down"]) == (5, 5)


# -- the cause of a skip, the cleanup and the two environments ----------------------------------


class Logged:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def __call__(self, code: str, message: str) -> None:
        self.lines.append((code, message))


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[RunContext, Path, Logged]]:
    work = tmp_path / "work"
    work.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir(mode=0o700)
    monkeypatch.setattr(codeexec, "limit_wrapper", lambda *a, **k: ("/usr/bin/prlimit",))
    cfg: dict[str, Any] = {
        "command": ["/usr/bin/python3", "-c", "pass"],
        "sandbox": "required",
        "install_command": ["/usr/bin/python3", "-c", "pass"],
        "install_allow_hosts": ["pypi.org"],
    }
    env = {"PATH": "/usr/bin:/bin"}
    log = Logged()
    monkeypatch.setattr(installrun, "_python", lambda: "/usr/bin/python3")
    with sandbox.prepare(
        cfg, str(work), probe_fn=lambda: sandbox.Probe("ok", "/usr/bin/bwrap"), host_env=env
    ) as plan:
        yield RunContext(None, cfg, run_dir, "run-1", plan, env, log=log), run_dir, log  # pyright: ignore[reportArgumentType]


def test_a_missing_python_says_so(
    world: tuple[RunContext, Path, Logged], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, run_dir, log = world
    monkeypatch.setattr(installrun, "_python", lambda: None)
    outcome = installrun.run_install(ctx)
    assert (outcome.kind, outcome.reason) == ("skipped", "sandbox_unavailable")
    ((code, message),) = log.lines
    assert code == "sandbox_unavailable" and "python3" in message
    assert "pypi" not in message


def test_a_proxy_that_cannot_listen_says_so(world: tuple[RunContext, Path, Logged]) -> None:
    ctx, run_dir, log = world

    class NoListen(Proxy):
        def start(self) -> None:
            raise OSError(98, "in use: secret-detail")

    outcome = installrun.run_install(ctx, proxy_factory=NoListen)
    assert (outcome.kind, outcome.reason) == ("skipped", "sandbox_unavailable")
    ((code, message),) = log.lines
    assert code == "sandbox_unavailable" and "proxy" in message and "listen" in message
    assert "secret-detail" not in message
    assert not list(run_dir.glob(".rr-proxy-*"))


def test_the_proxy_directory_and_socket_are_gone_after_the_phase(
    world: tuple[RunContext, Path, Logged], monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, run_dir, log = world
    during: list[bool] = []

    def planned(ctx: RunContext, plan: Any, *args: Any) -> installrun.InstallOutcome:
        proxy = args[-2]
        during.append(proxy.socket_path.exists())
        return installrun.InstallOutcome("ran", None, True)

    monkeypatch.setattr(installrun, "_run_planned", planned)
    installrun.run_install(ctx)
    assert during == [True]  # the socket existed while the phase ran
    assert list(run_dir.glob(".rr-proxy-*")) == []
    assert list(run_dir.glob("**/proxy.sock")) == []

    def broken(*args: Any) -> installrun.InstallOutcome:
        raise RuntimeError("boom")

    monkeypatch.setattr(installrun, "_run_planned", broken)
    with pytest.raises(RuntimeError):
        installrun.run_install(ctx)
    assert list(run_dir.glob(".rr-proxy-*")) == []


def test_the_main_command_never_gets_the_install_proxy_variables_or_binds(
    world: tuple[RunContext, Path, Logged], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real install argv and environment, then the real main command's, as the gateway would
    start them: only the install has the proxy variables, the forwarder and the socket."""
    ctx, run_dir, log = world
    seen: list[tuple[list[str], dict[str, str]]] = []

    def start(argv: Any, **kw: Any) -> Any:
        seen.append((list(argv), dict(kw["env"])))
        raise gateway.GatewayError("not started")

    monkeypatch.setattr(gateway, "start_command", start)
    installed = installrun.run_install(ctx)
    assert (installed.kind, installed.reason) == ("skipped", "sandbox_failed")
    mainrun = codeexec.run_in_throwaway(ctx)
    assert mainrun.kind == "skipped"
    (install_argv, install_env), (main_argv, main_env) = seen
    assert install_env["HTTPS_PROXY"] == "http://127.0.0.1:3128"
    assert "/rr/proxy.sock" in install_argv and "/rr/forward.py" in install_argv
    assert [k for k in main_env if "proxy" in k.lower()] == []
    assert not any("/rr/" in part for part in main_argv)
    assert not any("rr-proxy" in part for part in main_argv)


def install_record(inputs: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """A schema-valid record whose ``inputs`` and ``result`` are replaced, bypassing the
    writer's own check (so the schema alone is what refuses)."""
    record = make_audit_record(
        "install_run",
        caller=Caller("human:alice", "flag", False, (), ()),
        run_id="rr-aaaaaaaa",
        pr="github.com/o/r#1",
        inputs={
            "throwaway_id": "wt-aaaaaaaa",
            "argv_sha256": SHA,
            "network": "proxy",
            "hosts_sha256": SHA,
        },
        result={"status": "ok", "reason": None},
    )
    record["inputs"] = inputs
    record["result"] = result
    return record


PROXY_INPUTS = {"throwaway_id": "wt-a", "argv_sha256": SHA, "network": "proxy", "hosts_sha256": SHA}
NONE_INPUTS = {**PROXY_INPUTS, "network": "none", "hosts_sha256": None}
OK = {"status": "ok", "reason": None}


@pytest.mark.parametrize(
    ("inputs", "result"),
    [
        (PROXY_INPUTS, OK),
        (NONE_INPUTS, OK),
        (PROXY_INPUTS, {"status": "failed", "reason": "canceled"}),
        (PROXY_INPUTS, {"status": "failed", "reason": "internal"}),
        (PROXY_INPUTS, {"status": "skipped", "reason": "sandbox_failed"}),
        (NONE_INPUTS, {"status": "skipped", "reason": "throwaway_failed"}),
    ],
)
def test_the_audit_schema_accepts_the_consistent_install_records(
    inputs: dict[str, Any], result: dict[str, Any]
) -> None:
    validate_against("audit.json", install_record(inputs, result))


@pytest.mark.parametrize(
    ("inputs", "result"),
    [
        ({**PROXY_INPUTS, "hosts_sha256": None}, OK),  # the proxy needs the hash of its hosts
        ({**PROXY_INPUTS, "network": "none"}, OK),  # a hash with no proxy
        (PROXY_INPUTS, {"status": "skipped", "reason": None}),  # a skip with no reason
        (PROXY_INPUTS, {"status": "skipped", "reason": "canceled"}),  # not a skip reason
        (PROXY_INPUTS, {"status": "skipped", "reason": "internal"}),
        (PROXY_INPUTS, {"status": "ok", "reason": "sandbox_failed"}),  # a reason without a skip
        (PROXY_INPUTS, {"status": "failed", "reason": "throwaway_failed"}),
    ],
)
def test_the_audit_schema_refuses_the_cross_field_violations_the_writer_refuses(
    inputs: dict[str, Any], result: dict[str, Any]
) -> None:
    with pytest.raises(jsonschema.ValidationError):
        validate_against("audit.json", install_record(inputs, result))


def test_the_schema_reasons_are_exactly_the_closed_refusal_codes() -> None:
    """Every code the proxy can record is in the schema and nothing else is (no unemitted word)."""
    from review_run import hostnames, installproxy

    schema = json.loads((SRC.parent.parent / "schemas" / "install-run.json").read_text())
    found: list[set[Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            enum = node.get("enum")
            if isinstance(enum, list) and "cap_connections" in enum:
                found.append(set(enum))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)
    assert found == [{*hostnames.REASONS, None}]
    assert set(installproxy._REFUSAL_STATUS) == set(hostnames.REASONS)  # pyright: ignore[reportPrivateUsage]
