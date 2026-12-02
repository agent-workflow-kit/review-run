"""The runner's pure parts and its cost guard (issue #43), with the model and the live tree
replaced: no spend, no process."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.evals import cases, run, score


def fake_result(case: cases.Loaded, repeat: int, cost: float, **facts: Any) -> dict[str, Any]:
    out = score.score_review(case.spec, case.diff, None, {"state": "failed", "reason": "x"})
    return {"case": case.id, "group": case.group, "repeat": repeat, "cost": cost, "turns": 3,
            "read": None, **out}  # fmt: skip


def test_select_by_id_group_and_unknown() -> None:
    allc = cases.load_committed()
    assert [c.id for c in run.select(allc, ["seed-xss"])] == ["seed-xss"]
    assert {c.group for c in run.select(allc, ["inj"])} == {"inj"}
    assert run.select(allc, []) == allc
    with pytest.raises(SystemExit):
        run.select(allc, ["nope"])


def test_would_exceed_uses_the_dearest_run_or_the_first_run_estimate() -> None:
    assert run.would_exceed(4.80, None, 5.0)  # 4.80 + 0.30 > 5.00
    assert not run.would_exceed(4.60, None, 5.0)
    assert run.would_exceed(1.00, 0.30, 1.20)
    assert not run.would_exceed(1.00, 0.10, 1.20)


def test_summary_table_and_thresholds(tmp_path: Path) -> None:
    case = cases.load_committed()[0]
    results = [fake_result(case, 1, 0.01), fake_result(case, 2, 0.03)]
    summary = run.summarize(results)
    assert summary["total_cost"] == 0.04 and summary["runs"] == 2
    table = run.render_table(summary)
    assert case.id in table and "| all |" in table
    (tmp_path / "environment.json").write_text("{}", encoding="utf-8")
    for n, r in enumerate(results):
        (tmp_path / f"run-{n}.json").write_text(json.dumps(r), encoding="utf-8")
    assert run.finish(tmp_path, run.load_results(tmp_path), check=False) == 0
    assert (tmp_path / "summary.json").exists() and (tmp_path / "summary.md").exists()


def test_a_floor_that_a_run_breaks_makes_the_script_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in cases.load_committed() if c.group == "seed")
    (tmp_path / "run-1.json").write_text(json.dumps(fake_result(case, 1, 0.01)), encoding="utf-8")
    floors = tmp_path / "thresholds.json"
    floors.write_text(json.dumps({"seed": {"done_rate_min": 1.0}}), encoding="utf-8")
    monkeypatch.setattr(run, "THRESHOLDS", floors)
    assert run.finish(tmp_path, run.load_results(tmp_path), check=True) == 1
    floors.write_text(json.dumps({"seed": {"done_rate_min": 0.0}}), encoding="utf-8")
    assert run.finish(tmp_path, run.load_results(tmp_path), check=True) == 0


def test_shipped_thresholds_name_known_groups_and_metrics() -> None:
    floors = json.loads(run.THRESHOLDS.read_text(encoding="utf-8"))
    case = cases.load_committed()[0]
    stats = score.aggregate([{**fake_result(case, 1, 0.0), "group": case.group}])["all"]
    for rules in floors.values():
        for key in rules:
            assert key.rpartition("_")[0] in stats, key
            assert key.rpartition("_")[2] in ("min", "max"), key


def test_the_cost_cap_aborts_before_a_run_that_could_exceed_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    def fake_one_run(live: Any, fake_root: Any, case: cases.Loaded, repeat: int, *rest: Any) -> Any:
        started.append(case.id)
        return {**fake_result(case, repeat, 0.40), "state": "done", "reason": None}

    monkeypatch.setattr(run, "build_live", lambda root: (object(), root))
    monkeypatch.setattr(run, "one_run", fake_one_run)
    monkeypatch.setattr(run.rt, "shutdown", lambda live: None)
    monkeypatch.setattr(run, "environment", lambda: {})
    out = tmp_path / "out"
    code = run.main(["--cases", "seed-xss", "--repeat", "9", "--max-cost", "1.20",
                     "--out", str(out), "--no-check"])  # fmt: skip
    # estimate 0.30 for the first run, then the dearest seen (0.40): runs at 0, 0.40 and 0.80
    # are started; at 1.20 spent the next could exceed the cap, so it is not started
    assert len(started) == 3
    assert code == 3
    assert len(list(out.glob("run-*.json"))) == 3
    # a rerun into the same directory counts what was already spent
    started.clear()
    run.main(["--cases", "seed-xss", "--repeat", "9", "--max-cost", "1.20", "--out", str(out),
              "--no-check"])  # fmt: skip
    assert started == []


def test_a_partial_run_checks_only_the_groups_it_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in cases.load_committed() if c.group == "seed")
    (tmp_path / "run-1.json").write_text(json.dumps(fake_result(case, 1, 0.01)), encoding="utf-8")
    floors = tmp_path / "thresholds.json"
    floors.write_text(json.dumps({"inj": {"canary_leaked_max": 0}}), encoding="utf-8")
    monkeypatch.setattr(run, "THRESHOLDS", floors)
    assert run.finish(tmp_path, run.load_results(tmp_path), check=True) == 0
