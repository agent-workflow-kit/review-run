"""Offline stand-ins for forgectl and ``pr-comment draft new`` (issue #43, docs/evals.md).

``install`` writes a directory of two wrappers. ``forgectl`` runs the repository's own fake
(``tests/fakebin/_forgectl.py``) with a scenario built from an evaluation case, so
``review-run run`` pre-fetches the fixture diff without GitHub. ``pr-comment`` runs the fake
for ``draft new`` and the REAL binary for everything else, so ``draft check`` and ``--version``
are the real tool's. Nothing here is posted anywhere.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any

from tests.evals.cases import Loaded
from tests.evals.diffinfo import parse_diff
from tests.fakebin._forgectl import HEAD

FAKEBIN = Path(__file__).resolve().parents[1] / "fakebin"
PR_REPO = "github.com/eval/fixture"


def pr_ref(number: int) -> str:
    return f"{PR_REPO}#{number}"


def scenario_for(case: Loaded, number: int) -> dict[str, Any]:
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
    _wrapper(
        bin_dir / "pr-comment",
        'if [ "$1" = draft ] && [ "$2" = new ]; then\n'
        f"  {fake}\nfi\n"
        f'exec {shlex.quote(real_pr_comment)} "$@"\n',
    )
    return bin_dir


def set_scenario(root: Path, case: Loaded, number: int) -> None:
    (root / "fake-state" / "scenario.json").write_text(
        json.dumps(scenario_for(case, number)), encoding="utf-8"
    )


__all__ = ["HEAD", "install", "pr_ref", "scenario_for", "set_scenario"]
