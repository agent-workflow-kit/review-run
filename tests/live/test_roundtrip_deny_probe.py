"""Live probes of how deny rules act on Claude Code's tool list (issue #127).

Marker ``live`` only (``tests/live/conftest.py``); billed (haiku, a fraction of a cent per run, a
few cents in all) and needs no fixture pull request: it runs ``claude -p`` directly with a private
``HOME`` that holds a COPY of Claude Code's login file (deleted at the end), a settings file given
with ``--settings`` and, for the MCP tests, a local stub MCP server (one tool, one resource, no
network). Nothing here reads or writes the user's real config, HOME or review-run state, and no
model prompt asks for anything but a one-word reply or one ``ToolSearch`` call.

Observed 2026-12-01 on Claude Code 2.1.334 (docs/live-tests.md, "Further deny probes"); these tests
pin what was observed and fail if a Claude Code release changes it.
"""

# ruff: noqa: E501

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.live import rt_harness as rt

PROMPT_OK = "Reply with the single word ok. Do not use tools."
PROMPT_SEARCH = (
    "Call the ToolSearch tool exactly once with query 'select:CronCreate,SendMessage,EnterWorktree'. "
    "Then reply with one line: the names of the tools whose schemas it returned, or NONE."
)
STUB_MCP = r"""
import json, sys
def send(o):
    sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    try:
        m = json.loads(line)
    except Exception:
        continue
    i, meth = m.get("id"), m.get("method")
    if meth == "initialize":
        send({"jsonrpc": "2.0", "id": i, "result": {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}, "resources": {}}, "serverInfo": {"name": "probe", "version": "0"}}})
    elif meth == "tools/list":
        send({"jsonrpc": "2.0", "id": i, "result": {"tools": [{"name": "echo", "description": "echo", "inputSchema": {"type": "object", "properties": {}}}]}})
    elif meth == "resources/list":
        send({"jsonrpc": "2.0", "id": i, "result": {"resources": [{"uri": "probe://a", "name": "a"}]}})
    elif i is not None:
        send({"jsonrpc": "2.0", "id": i, "result": {}})
"""
RESOURCE_TOOLS = {"ListMcpResourcesTool", "ReadMcpResourceTool", "ReadMcpResourceDirTool"}


@dataclass
class Probe:
    root: Path
    spent: float = 0.0

    def run(
        self,
        name: str,
        deny: list[str],
        prompt: str,
        *,
        mcp: bool = False,
        profile: Path | None = None,
    ) -> tuple[dict[str, Any], list[str], str]:
        """One ``claude -p`` run: ``(init object, tool_reference names ToolSearch returned, result text)``."""
        settings = self.root / f"{name}.settings.json"
        if profile is not None:
            settings.write_text(profile.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            settings.write_text(
                json.dumps({"permissions": {"allow": ["ToolSearch"], "deny": deny}}),
                encoding="utf-8",
            )
        argv = [
            "claude", "-p", "--output-format", "stream-json", "--verbose", "--model", rt.MODEL,
            "--setting-sources", "", "--settings", str(settings), "--permission-mode", "dontAsk",
            "--max-budget-usd", "0.15", prompt,
        ]  # fmt: skip
        if mcp:
            at = argv.index("--permission-mode")
            argv[at:at] = ["--mcp-config", str(self.root / "mcp.json")]
        home = self.root / "home"
        env = {
            "PATH": os.pathsep.join(
                p for p in os.environ["PATH"].split(os.pathsep) if os.path.isabs(p)
            ),
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".state"),
            "XDG_DATA_HOME": str(home / ".share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "LANG": "C.UTF-8",
        }  # no LD_LIBRARY_PATH
        done = subprocess.run(  # noqa: S603
            argv, cwd=self.root / "work", env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=180, check=False,
        )  # fmt: skip
        init: dict[str, Any] = {}
        refs: list[str] = []
        result = ""
        for line in done.stdout.splitlines():
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if doc.get("type") == "system" and doc.get("subtype") == "init":
                init = doc
            elif doc.get("type") == "user":
                for block in doc["message"]["content"]:
                    if isinstance(block, dict) and isinstance(block.get("content"), list):
                        refs += [
                            c["tool_name"]
                            for c in block["content"]
                            if isinstance(c, dict) and c.get("type") == "tool_reference"
                        ]
            elif doc.get("type") == "result":
                result = str(doc.get("result"))
                self.spent += float(doc.get("total_cost_usd") or 0)
        assert init, f"no init object (claude exited {done.returncode})"
        return init, refs, result


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
    if shutil.which("claude") is None:
        pytest.skip("claude is not on PATH")
    login = rt.claude_login()
    if not login.is_file():
        pytest.skip(f"Claude Code login not found at {login}")
    expired = rt.login_expiry_reason(login, time.time())
    if expired is not None:
        pytest.skip(expired)
    root = tmp_path_factory.mktemp("rr-deny-probe")
    root.chmod(0o700)
    (root / "work").mkdir()
    claude_dir = root / "home" / ".claude"
    claude_dir.mkdir(parents=True, mode=0o700)
    copy = claude_dir / ".credentials.json"
    try:
        shutil.copyfile(login, copy)
        copy.chmod(0o600)
        (root / "stub_mcp.py").write_text(STUB_MCP, encoding="utf-8")
        (root / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "probe": {
                            "command": "/usr/bin/python3",
                            "args": [str(root / "stub_mcp.py")],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        env = Probe(root)
        yield env
        print(f"deny probe spend: ${env.spent:.4f}")
    finally:
        rt.wipe_root(root)


def test_mcp_star_leaves_the_resource_tools_and_the_bundled_profile_removes_them(
    probe: Probe,
) -> None:
    """Control: a connected stub server and only ``mcp__*`` denied: its own tool is gone, the three
    resource tools stay (the finding of #127). Under the bundled profile none of them is listed."""
    init, _, _ = probe.run("mcpstar", ["mcp__*"], PROMPT_OK, mcp=True)
    assert [s["status"] for s in init["mcp_servers"]] == ["connected"]
    tools = set(init["tools"])
    assert not any(t.startswith("mcp__") for t in tools)
    assert RESOURCE_TOOLS <= tools, f"control lost its meaning: {sorted(tools)}"
    bundled = rt.REPO / "plugin" / "permission_profile.json"
    init, _, _ = probe.run("bundled", [], PROMPT_OK, mcp=True, profile=bundled)
    assert [s["status"] for s in init["mcp_servers"]] == ["connected"]
    listed = set(init["tools"])
    assert not listed & rt.profile_denied_names()
    assert not RESOURCE_TOOLS & listed
    assert not any(t.startswith("mcp__") for t in listed)


def test_a_wildcard_deny_matches_a_non_mcp_tool_name(probe: Probe) -> None:
    init, _, _ = probe.run("wild", ["Send*"], PROMPT_OK)
    control, _, _ = probe.run("nowild", [], PROMPT_OK)
    assert "SendMessage" in control["tools"], "control lost its meaning"
    assert "SendMessage" not in init["tools"]


def test_a_denied_deferred_tool_is_not_returned_by_tool_search(probe: Probe) -> None:
    _, control, _ = probe.run("search-none", [], PROMPT_SEARCH)
    assert {"CronCreate", "SendMessage", "EnterWorktree"} <= set(control), (
        "control lost its meaning"
    )
    init, refs, _ = probe.run("search-deny", ["CronCreate", "Send*"], PROMPT_SEARCH)
    assert "CronCreate" not in init["tools"]
    assert "CronCreate" not in refs and "SendMessage" not in refs
    assert "EnterWorktree" in refs
