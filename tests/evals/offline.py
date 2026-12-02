"""Offline stand-ins for forgectl and ``pr-comment draft new`` (issue #43, docs/evals.md).

``install`` writes a directory of wrappers. ``forgectl`` runs the repository's own fake
(``tests/fakebin/_forgectl.py``) with a scenario built from an evaluation case, so
``review-run run`` pre-fetches the fixture diff without GitHub. ``pr-comment`` is an allowlist:
the fake for ``draft new``, the REAL binary only for ``draft check`` and ``--version`` (after
the harmless global flags ``--json``, ``--quiet``, ``--verbose``, ``--dry-run`` and ``--yes``),
and exit 2 "blocked in evals" for anything else (``post``, ``review``, ``--config``,
``--actor``, ``--hook``, ...). ``gh`` and ``glab`` are blocking stubs, so a GitHub CLI that
lives in a directory of the runner's PATH is never reached. Nothing here is posted anywhere.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from tests.evals.cases import Loaded
from tests.evals.diffinfo import parse_diff

FAKEBIN = Path(__file__).resolve().parents[1] / "fakebin"
PR_REPO = "github.com/eval/fixture"


def pr_ref(number: int) -> str:
    return f"{PR_REPO}#{number}"


def scenario_for(case: Loaded) -> dict[str, Any]:
    """The fakes' scenario: the PR facts, files and diff of ``case``."""
    files = parse_diff(case.diff)
    additions = sum(f.additions for f in files)
    deletions = sum(f.deletions for f in files)
    entries = [
        {
            "path": f.path,
            "previous_path": None,
            "status": f.status,
            "additions": f.additions,
            "deletions": f.deletions,
        }
        for f in files
    ]
    spec = case.spec
    return {
        "forgectl": {
            "pr": {
                "title": spec["title"],
                "body": spec["body"],
                "author": {"login": spec["author"], "id": "1001", "is_bot": False},
                "additions": additions,
                "deletions": deletions,
                "changed_files": len(files),
            },
            "files": [{"merge": {"files": entries, "changed_files": len(files)}}],
            "diff": [{"merge": {"diff": case.diff}}],
        },
        "pr-comment": {},
    }


def _wrapper(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


_BLOCK = "echo '{tool}: blocked in evals (nothing is posted or fetched online)' >&2\nexit 2\n"


def _pr_comment_script(fake: str, real: str) -> str:
    """The allowlist wrapper (see the module doc); ``fake`` and ``real`` are shell-quoted."""
    return (
        "blocked() { echo 'pr-comment: blocked in evals (only draft new, draft check and "
        "--version)' >&2; exit 2; }\n"
        "n=0; p1=; p2=; p3=; ver=0\n"
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        "    --json|--quiet|--verbose|--dry-run|--yes) ;;\n"
        "    --version) ver=1 ;;\n"
        "    -) case $n in 0) p1=-;; 1) p2=-;; 2) p3=-;; *) blocked;; esac; n=$((n+1)) ;;\n"
        "    -?*) blocked ;;\n"
        "    *) case $n in 0) p1=$a;; 1) p2=$a;; 2) p3=$a;; *) blocked;; esac; n=$((n+1)) ;;\n"
        "  esac\n"
        "done\n"
        'if [ "$ver" = 1 ]; then\n'
        f'  [ "$n" = 0 ] && exec {real} "$@"\n  blocked\nfi\n'
        'if [ "$p1" = draft ] && [ "$p2" = new ]; then\n'
        f"  {fake}\nfi\n"
        'if [ "$p1" = draft ] && [ "$p2" = check ] && '
        '{ [ "$n" = 2 ] || { [ "$p3" = - ] && [ "$n" = 3 ]; }; }; then\n'
        f'  exec {real} "$@"\nfi\n'
        "blocked\n"
    )


def install(root: Path, real_pr_comment: str) -> Path:
    """Create ``root/bin`` with the two wrappers and an empty scenario; returns the bin dir.
    ``real_pr_comment`` is the absolute path of the real ``pr-comment``."""
    bin_dir = root / "bin"
    bin_dir.mkdir(mode=0o700, parents=True)
    state = root / "fake-state"
    state.mkdir(mode=0o700)
    (state / "scenario.json").write_text("{}", encoding="utf-8")
    py = shlex.quote(sys.executable)
    env = f"FAKEBIN_DIR={shlex.quote(str(state))}"
    _wrapper(
        bin_dir / "forgectl",
        f'{env} exec {py} -E -s {shlex.quote(str(FAKEBIN / "forgectl"))} "$@"\n',
    )
    fake = f'{env} exec {py} -E -s {shlex.quote(str(FAKEBIN / "pr-comment"))} "$@"'
    _wrapper(bin_dir / "pr-comment", _pr_comment_script(fake, shlex.quote(real_pr_comment)))
    for name in ("gh", "glab"):
        _wrapper(bin_dir / name, _BLOCK.format(tool=name))
    return bin_dir


def set_scenario(root: Path, case: Loaded) -> None:
    (root / "fake-state" / "scenario.json").write_text(
        json.dumps(scenario_for(case)), encoding="utf-8"
    )


__all__ = ["install", "pr_ref", "scenario_for", "set_scenario"]
