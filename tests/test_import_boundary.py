"""Only ``gateway.py`` may spawn a process or touch the network (CLAUDE.md, plan conventions).

An AST scan of every module under ``src/`` (never a text grep, so comments and strings do not
trip it) refuses imports of process and HTTP machinery and calls that start a process.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "review_run"

FORBIDDEN_MODULES = {
    "subprocess",
    "pty",
    "multiprocessing",
    "socket",
    "ssl",
    "http",
    "urllib",
    "requests",
    "httpx",
    "aiohttp",
    "asyncio.subprocess",
    "pexpect",
    "sh",
    "plumbum",
    "_posixsubprocess",
    "ctypes",
    "webbrowser",
    "concurrent.futures.process",
}
FORBIDDEN_OS = {
    "system", "popen", "fork", "forkpty", "execv", "execve", "execvp", "execvpe", "execl",
    "execle", "execlp", "execlpe", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
    "spawnve", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp",
}  # fmt: skip
FORBIDDEN_NAMES = {"__import__", "import_module"}  # dynamic imports dodge the scan
ASYNC_SPAWN = {
    "create_subprocess_exec", "create_subprocess_shell", "subprocess_exec", "subprocess_shell",
}  # fmt: skip
#: Names that must not even appear as a string constant handed to getattr.
GETATTR_FORBIDDEN = FORBIDDEN_OS | FORBIDDEN_NAMES | ASYNC_SPAWN | {"subprocess", "Popen"}


def violations(source: str, allowed: frozenset[str] = frozenset()) -> list[str]:
    """What ``source`` does that only a gateway may; ``allowed`` names modules this one may import
    (``netgateway.py``: ``socket``)."""
    found: list[str] = []
    tree = ast.parse(source)
    os_aliases = {"os"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if alias.name in allowed:
                    continue
                if alias.name in FORBIDDEN_MODULES or top in FORBIDDEN_MODULES:
                    found.append(f"import {alias.name}")
                if alias.name == "os" and alias.asname:
                    os_aliases.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module in FORBIDDEN_MODULES or module.split(".")[0] in FORBIDDEN_MODULES:
                if module not in allowed:
                    found.append(f"from {module} import ...")
            found += [
                f"from {module} import {a.name}"
                for a in node.names
                if a.name in FORBIDDEN_NAMES | ASYNC_SPAWN
                or f"{module}.{a.name}" in FORBIDDEN_MODULES
            ]
            if module == "asyncio" and any(a.name == "subprocess" for a in node.names):
                found.append("from asyncio import subprocess")
            if module == "os" and any(a.name == "*" for a in node.names):
                found.append("from os import *")
            if module == "os":
                found += [f"from os import {a.name}" for a in node.names if a.name in FORBIDDEN_OS]
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id in os_aliases:
                if node.attr in FORBIDDEN_OS:
                    found.append(f"os.{node.attr}")
            if node.attr in FORBIDDEN_NAMES | ASYNC_SPAWN:
                found.append(node.attr)
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES | ASYNC_SPAWN:
            found.append(node.id)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr":
            if (
                len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in GETATTR_FORBIDDEN
            ):
                found.append(f"getattr(..., {node.args[1].value!r})")
    return sorted(set(found))


#: Programs the gateway starts as scripts (never imported by the tool): like the supervisor program
#: embedded in ``gateway.py``, they are part of the gateway and may spawn.
GATEWAY_PROGRAMS = {"supervisor_darwin.py", "forward_program.py"}
#: The gateway proper: ``gateway.py`` starts processes, ``netgateway.py`` (design D-55, the install
#: phase's proxy) is the only module that opens sockets, and reads ``forward_program.py``.
GATEWAY_MODULES = {"gateway.py", "netgateway.py"}
#: What a gateway module may import that the scan otherwise forbids: ``gateway.py`` is not scanned
#: (it spawns); ``netgateway.py`` is scanned with everything forbidden except ``socket``.
SCANNED_GATEWAY_ALLOWANCE = {"netgateway.py": frozenset({"socket"})}


def allowance(path: Path) -> frozenset[str]:
    return (
        SCANNED_GATEWAY_ALLOWANCE.get(path.name, frozenset()) if path.parent == SRC else frozenset()
    )


def modules() -> list[Path]:
    return sorted(
        p
        for p in SRC.rglob("*.py")
        if (p.name != "gateway.py" or p.parent != SRC)
        and (p.name not in GATEWAY_PROGRAMS or p.parent != SRC)
    )


GATEWAY_PROGRAM_NAMES = {name.removesuffix(".py") for name in GATEWAY_PROGRAMS}


def names_a_gateway_program(source: str) -> list[str]:
    """Every import of, or string that names, a gateway program (never imported by the tool)."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [
                f"import {a.name}"
                for a in node.names
                if a.name.split(".")[-1] in GATEWAY_PROGRAM_NAMES
            ]
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[-1] in GATEWAY_PROGRAM_NAMES:
                found.append(f"from {module} import ...")
            found += [
                f"from {module} import {a.name}"
                for a in node.names
                if a.name.split(".")[-1] in GATEWAY_PROGRAM_NAMES
            ]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if any(name in node.value for name in GATEWAY_PROGRAM_NAMES):
                found.append(f"string {node.value!r}")
    return found


def test_a_gateway_program_is_never_imported_by_the_tool() -> None:
    importers = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if (p.name not in GATEWAY_MODULES or p.parent != SRC)
        and p.name not in GATEWAY_PROGRAMS
        and names_a_gateway_program(p.read_text(encoding="utf-8"))
    ]
    assert importers == []


@pytest.mark.parametrize(
    "source",
    [
        "import supervisor_darwin",
        "import supervisor_darwin as sd",
        "import review_run.supervisor_darwin",
        "import review_run.supervisor_darwin as sd",
        "from review_run import supervisor_darwin",
        "from review_run import supervisor_darwin as sd",
        "from . import supervisor_darwin",
        "from .supervisor_darwin import main",
        "from review_run.supervisor_darwin import main",
        "import importlib\nimportlib.import_module('review_run.supervisor_darwin')",
        "path = 'supervisor_darwin.py'",
    ],
)
def test_the_gateway_program_check_catches_every_way_to_name_it(source: str) -> None:
    assert names_a_gateway_program(source) != []


@pytest.mark.parametrize(
    "source",
    ["import os", "from review_run import gateway", "# supervisor_darwin\nx = 1"],
)
def test_the_gateway_program_check_allows_ordinary_code(source: str) -> None:
    assert names_a_gateway_program(source) == []


def test_the_scan_sees_the_source_tree() -> None:
    assert len(modules()) >= 5  # cli, errors, durations, fsmodes, ... (a wrong path fails here)


@pytest.mark.parametrize("path", modules(), ids=lambda p: str(p.relative_to(SRC)))
def test_no_module_outside_the_gateway_spawns_a_process(path: Path) -> None:
    assert violations(path.read_text(encoding="utf-8"), allowance(path)) == []


def test_netgateway_is_scanned_and_may_import_only_socket_of_the_forbidden() -> None:
    """The second gateway opens sockets and nothing else that the scan forbids."""
    assert SRC / "netgateway.py" in modules()
    assert allowance(SRC / "netgateway.py") == {"socket"}
    allowed = allowance(SRC / "netgateway.py")
    assert violations("import socket\nsocket.socket()", allowed) == []
    assert violations("from socket import socket", allowed) == []
    for source in (
        "import subprocess",
        "import ssl",
        "import http.client",
        "import ctypes",
        "import os\nos.system('x')",
        "from os import popen",
        "import multiprocessing",
        "import asyncio\nasyncio.create_subprocess_exec('x')",
        "__import__('subprocess')",
    ):
        assert violations(source, allowed) != [], source
    assert violations("import socket") != []  # every other module: refused


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "from subprocess import run",
        "import os, subprocess",
        "import socket",
        "import http.client",
        "from urllib.request import urlopen",
        "import urllib.request",
        "import multiprocessing",
        "from asyncio import subprocess",
        "import asyncio.subprocess",
        "import os\nos.system('x')",
        "import os as o\no.execv('/x', [])",
        "from os import popen",
        "import os\nos.posix_spawn('/x', [], {})",
        "__import__('subprocess')",
        "import importlib\nimportlib.import_module('subprocess')",
        "import asyncio\nasyncio.create_subprocess_exec('x')",
        "import asyncio\nasyncio.create_subprocess_shell('x')",
        "from asyncio import create_subprocess_exec",
        "import asyncio\nasyncio.get_event_loop().subprocess_exec(None, 'x')",
        "loop.subprocess_shell(None, 'x')",
        "import _posixsubprocess",
        "from _posixsubprocess import fork_exec",
        "import ctypes",
        "from ctypes import CDLL",
        "import webbrowser",
        "import concurrent.futures.process",
        "from concurrent.futures import process",
        "from concurrent.futures.process import ProcessPoolExecutor",
        "import multiprocessing.pool",
        "from os import *",
        "import os\ngetattr(os, 'system')('x')",
        "import os\ngetattr(os, 'posix_spawn')",
        "getattr(__builtins__, '__import__')('subprocess')",
        "import asyncio\ngetattr(asyncio, 'create_subprocess_exec')",
        "import importlib\ngetattr(importlib, 'import_module')",
    ],
)
def test_the_scan_catches_every_way_in(source: str) -> None:
    assert violations(source) != []


@pytest.mark.parametrize(
    "source",
    [
        "import os\nos.getpid()\nos.path.join('a', 'b')",
        "# import subprocess\nx = 'subprocess.run'",
        "from review_run import gateway\ngateway.run(['x'], timeout=1)",
        "from concurrent.futures import ThreadPoolExecutor",
        "getattr(obj, 'name')",
    ],
)
def test_the_scan_allows_ordinary_code(source: str) -> None:
    assert violations(source) == []


def test_the_gateway_is_the_one_place_that_does() -> None:
    assert "import subprocess" in (SRC / "gateway.py").read_text(encoding="utf-8")
