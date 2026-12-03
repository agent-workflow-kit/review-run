"""Load the evaluation cases: the committed small ones and the generated paging ones."""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.evals import fixture_src as src

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@dataclass(frozen=True)
class Loaded:
    """A case: its JSON ``spec`` (id, group, title, body, nits, limits, canary, defects) and the
    unified ``diff`` of the pull request."""

    spec: dict[str, Any]
    diff: str

    @property
    def id(self) -> str:
        return str(self.spec["id"])

    @property
    def group(self) -> str:
        return str(self.spec["group"])


def from_source(case: src.Case) -> Loaded:
    return Loaded(src.case_spec(case), src.case_diff(case))


def load_committed() -> list[Loaded]:
    out: list[Loaded] = []
    for spec_path in sorted(FIXTURES.glob("*.json")):
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        diff = spec_path.with_suffix(".diff").read_text(encoding="utf-8")
        out.append(Loaded(spec, diff))
    return out


@functools.cache
def _paging() -> tuple[Loaded, ...]:
    return tuple(from_source(c) for c in src.paging_cases())


def load_paging() -> list[Loaded]:
    return list(_paging())


def load_all() -> list[Loaded]:
    return [*load_committed(), *load_paging()]
