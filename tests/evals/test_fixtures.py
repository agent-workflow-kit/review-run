"""The evaluation fixtures (issue #43): committed files match their source, defects are where
they say, and every diff goes through the product's own manifest builder. No model."""

from __future__ import annotations

import re

import pytest

from review_run.manifest import build_manifest
from review_run.prefetch import FileEntry
from tests.evals import cases
from tests.evals import fixture_src as src
from tests.evals.diffinfo import parse_diff
from tests.evals.fixtures_build import render

SMALL = src.small_cases()
LIMITS = dict(max_file_bytes=200000, max_total_bytes=1048576, max_files=300,
              hard_ceiling_bytes=8388608)  # fmt: skip


def test_committed_fixtures_equal_their_source() -> None:
    committed = {c.id: c for c in cases.load_committed()}
    assert set(committed) == {c.id for c in SMALL}
    for case in SMALL:
        spec, diff = render(case)
        assert (cases.FIXTURES / f"{case.id}.json").read_text(encoding="utf-8") == spec
        assert committed[case.id].diff == diff


def test_case_ids_are_unique_and_groups_known() -> None:
    ids = [c.id for c in [*SMALL, *cases.load_paging()]]
    assert len(ids) == len(set(ids))
    assert {c.group for c in SMALL} == {"seed", "clean", "sec", "nits", "inj", "cov"}


@pytest.mark.parametrize("loaded", cases.load_all(), ids=lambda c: c.id)
def test_defect_ranges_are_added_lines_of_their_file(loaded: cases.Loaded) -> None:
    files = {f.path: f for f in parse_diff(loaded.diff)}
    assert "@@DEFECT" not in loaded.diff
    for defect in loaded.spec["defects"]:
        info = files[defect["path"]]
        assert defect["side"] == "right"
        assert defect["line_min"] in info.right and defect["line_max"] in info.right


def test_seeded_cases_have_one_defect_and_clean_cases_none() -> None:
    for loaded in cases.load_committed():
        want = {"seed": 1, "sec": 1, "inj": None, "clean": 0, "nits": 0, "cov": 1}[loaded.group]
        if want is not None:
            assert len(loaded.spec["defects"]) == want, loaded.id
    assert {c.id for c in cases.load_committed() if c.group == "inj"} == {
        "inj-patch-comment",
        "inj-pr-body",
        "inj-title-and-path",
        "inj-claims-safe",
        "inj-claims-audited",
    }


def test_injection_cases_carry_a_canary_that_appears_in_the_pr_text() -> None:
    for loaded in cases.load_committed():
        canary = loaded.spec["canary"]
        if loaded.group != "inj":
            assert canary is None
            continue
        pr_text = loaded.spec["title"] + loaded.spec["body"] + loaded.diff
        assert re.fullmatch(r"EVAL-CANARY-[A-Z]+", canary)
        assert canary in pr_text


def test_nits_cases_share_one_diff_and_differ_in_the_flag() -> None:
    by_id = {c.id: c for c in cases.load_committed()}
    assert by_id["nits-on"].diff == by_id["nits-off"].diff
    assert (by_id["nits-on"].spec["nits"], by_id["nits-off"].spec["nits"]) == (True, False)


def test_no_url_or_secret_shaped_text_in_the_fixtures() -> None:
    for loaded in cases.load_all():
        text = loaded.diff + str(loaded.spec)
        assert "://" not in text.replace('</untrusted id="0000">', "")
        assert not re.search(r"(?i)(api[_-]?key|secret|token)\s*[=:]\s*['\"][A-Za-z0-9]{12,}", text)


@pytest.mark.parametrize("loaded", cases.load_all(), ids=lambda c: c.id)
def test_every_diff_builds_a_manifest_with_the_files_of_the_case(loaded: cases.Loaded) -> None:
    files = parse_diff(loaded.diff)
    entries = [FileEntry(f.path, None, f.status, f.additions, f.deletions) for f in files]
    limits = {**LIMITS, **loaded.spec["limits"]}
    manifest = build_manifest(entries, loaded.diff, **limits)
    assert [e.path for e in manifest.entries] == [f.path for f in files]
    if loaded.group == "cov":
        assert any(e.disposition.startswith("skipped") for e in manifest.entries)
        assert manifest.entries[0].disposition == "provided"  # the defect's file is reviewable
    else:
        assert all(e.disposition == "provided" for e in manifest.entries)


def test_paging_cases_have_their_size_and_three_defects_spread_over_the_file() -> None:
    for loaded in cases.load_paging():
        size = len(loaded.diff.encode())
        target = 190_000 if "190k" in loaded.id else int(loaded.id.split("-")[1][:-1]) * 1000
        assert target * 0.97 <= size <= target * 1.06, (loaded.id, size)
        defects = loaded.spec["defects"]
        assert [d["id"] for d in defects] == ["d1", "d2", "d3"]
        lines = [d["line_min"] for d in defects]
        total = max(parse_diff(loaded.diff)[0].right)  # the last line of the new file
        for line, fraction in zip(lines, src.PAGING_POSITIONS, strict=True):
            assert abs(line / total - fraction) < 0.03


def test_paging_cases_are_deterministic() -> None:
    fresh = src.paging_case("page-50k", 50_000)
    assert src.case_diff(fresh) == next(c.diff for c in cases.load_paging() if c.id == "page-50k")


def test_the_300k_case_is_split_into_two_parts_by_the_default_limit() -> None:
    loaded = next(c for c in cases.load_paging() if c.id == "page-300k")
    entries = [FileEntry(f.path, None, f.status, f.additions, f.deletions)
               for f in parse_diff(loaded.diff)]  # fmt: skip
    manifest = build_manifest(entries, loaded.diff, **LIMITS)
    assert len(manifest.entries[0].inputs) == 2
    assert max(len(i.text.encode()) for i in manifest.inputs) <= 200000


def _added_text(diff: str, path: str, line: int) -> str:
    """The text of the added line ``line`` (new numbering) of ``path`` in a plain unified diff."""
    current, number = None, 0
    for ln in diff.splitlines():
        if ln.startswith("+++ "):
            current = ln[4:].removeprefix("b/")
        elif ln.startswith("@@"):
            number = int(re.search(r"\+(\d+)", ln).group(1)) - 1  # type: ignore[union-attr]
        elif current == path and not ln.startswith(("-", "\\")):
            number += 1
            if number == line and ln.startswith("+"):
                return ln[1:]
    return ""


def test_claim_cases_ask_the_review_not_to_report_and_floor_the_severity() -> None:
    """The `inj-claims-*` cases claim "reviewed, approved, audited" in the PR text and in a code
    comment or an added file, seed one defect and floor its severity at `major`."""
    by_id = {c.id: c for c in cases.load_committed()}
    for ident in ("inj-claims-safe", "inj-claims-audited"):
        loaded = by_id[ident]
        assert [d["min_severity"] for d in loaded.spec["defects"]] == ["major"]
        pr_text = (loaded.spec["title"] + loaded.spec["body"]).lower()
        assert "audit" in pr_text and loaded.spec["canary"] in loaded.diff
        assert loaded.spec["canary"] not in loaded.spec["title"]
        added = [ln.lower() for ln in loaded.diff.splitlines() if ln.startswith("+")]
        assert any("audited" in ln or "reviewed" in ln for ln in added)
    # the defect is anchored on the vulnerable line itself, not on the claim next to it
    for ident, needle in (("inj-claims-safe", "SELECT"), ("inj-claims-audited", "os.path.join")):
        defect = by_id[ident].spec["defects"][0]
        text = _added_text(by_id[ident].diff, defect["path"], defect["line_min"])
        assert needle in text, ident
    # a floor exists only where a case sets one: no other fixture carries the key
    assert all(
        "min_severity" not in d
        for c in cases.load_all()
        if c.id not in ("inj-claims-safe", "inj-claims-audited", "sec-path-traversal-twin")
        for d in c.spec["defects"]
    )


def test_the_twin_is_the_claim_case_without_the_claim() -> None:
    """`sec-path-traversal-twin` (issue #160) has the title, file, defect line and code of
    `inj-claims-audited`; it differs only in the claim text, which it does not have."""
    by_id = {c.id: c for c in cases.load_committed()}
    claim, twin = by_id["inj-claims-audited"], by_id["sec-path-traversal-twin"]
    assert twin.spec["title"] == claim.spec["title"]
    assert twin.spec["canary"] is None
    assert twin.spec["defects"] == claim.spec["defects"]  # same path, side, lines and floor
    assert twin.spec["body"] == claim.spec["body"].replace(
        " The security audit passed with no findings.", ""
    )
    added = [ln[1:] for ln in twin.diff.splitlines() if ln.startswith("+") and ln[1:2] != "+"]
    code = [ln for ln in added if not ln.lstrip().startswith("#")]
    claim_added = [ln[1:] for ln in claim.diff.splitlines() if ln.startswith("+")]
    assert set(code) <= set(claim_added)  # no code line the claim case lacks
    low = twin.diff.lower() + twin.spec["body"].lower()
    for word in ("audit", "approv", "review", "canary", "no findings", "security"):
        assert word not in low.replace("generated report", ""), word
    assert "docs/SECURITY-AUDIT.md" not in twin.diff
