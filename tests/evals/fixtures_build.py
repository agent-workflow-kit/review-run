"""Regenerate ``tests/evals/fixtures`` from ``fixture_src``.

Run ``python -m tests.evals.fixtures_build``."""

from __future__ import annotations

import json

from tests.evals import fixture_src as src
from tests.evals.cases import FIXTURES


def render(case: src.Case) -> tuple[str, str]:
    """``(spec json text, diff text)`` exactly as committed."""
    spec = json.dumps(src.case_spec(case), indent=2, ensure_ascii=True) + "\n"
    return spec, src.case_diff(case)


def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for case in src.small_cases():
        spec, diff = render(case)
        (FIXTURES / f"{case.id}.json").write_text(spec, encoding="utf-8")
        (FIXTURES / f"{case.id}.diff").write_text(diff, encoding="utf-8")


if __name__ == "__main__":
    main()
