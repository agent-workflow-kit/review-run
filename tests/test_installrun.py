"""The install phase's records and refusals (design D-55): ``install-run.json`` and the audit
record against their schemas, and the cases ``run_install`` refuses before any process starts."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from review_run import installrun, sandbox
from review_run.audit import Caller, make_audit_record
from review_run.coderun import RunContext
from review_run.errors import ReviewRunError
from review_run.installproxy import Proxy, ProxyLimits
from tests.conftest import validate_against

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
