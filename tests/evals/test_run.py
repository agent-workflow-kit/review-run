"""The runner's pure parts and its cost guard (issue #43), with the model and the live tree
replaced: no spend, no process."""

from __future__ import annotations

import json
import math
import os
import signal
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


@pytest.mark.parametrize(
    "path", [run.THRESHOLDS, run.THRESHOLDS.with_name("thresholds-security.json")]
)
def test_shipped_thresholds_name_known_groups_and_metrics(path: Path) -> None:
    floors = json.loads(path.read_text(encoding="utf-8"))
    case = cases.load_committed()[0]
    stats = score.aggregate([{**fake_result(case, 1, 0.0), "group": case.group}])["all"]
    known = {c.group for c in cases.load_all()} | {"all"}
    assert set(floors) <= known, set(floors) - known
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
    assert run.finish(tmp_path, run.load_results(tmp_path), check=True, subset=True) == 0
    # R12: a bare run or --report checks every floor; an unmeasured group is a break
    assert run.finish(tmp_path, run.load_results(tmp_path), check=True) == 1


# --------------------------------------------------------------------------------------------
# review round 1: R11 to R14, R17
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["nan", "-1", "0", "inf", "-inf", "abc"])
def test_max_cost_must_be_finite_and_positive(bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as info:
        run.main(["--max-cost", bad, "--out", "x"])
    assert info.value.code == 2


def test_bad_costs_fail_closed() -> None:
    nan, inf = math.nan, math.inf
    assert run.would_exceed(nan, 0.1, 5.0) and run.would_exceed(1.0, nan, 5.0)
    assert run.would_exceed(-1.0, 0.1, 5.0) and run.would_exceed(1.0, -0.1, 5.0)
    assert run.would_exceed(inf, None, 5.0)
    assert run.finite_cost(nan, 5.0) == 5.0 and run.finite_cost(-2, 5.0) == 5.0
    assert run.finite_cost(inf, 5.0) == 5.0 and run.finite_cost("1", 5.0) == 5.0
    assert run.finite_cost(0.25, 5.0) == 0.25 and run.finite_cost(None, 5.0) == 0.0


def test_a_dearest_of_zero_uses_the_first_run_estimate() -> None:
    assert run.would_exceed(4.80, 0.0, 5.0)
    assert not run.would_exceed(4.60, 0.0, 5.0)


class FakeCli:
    def __init__(self, doc: dict[str, Any], rc: int = 3) -> None:
        self._doc, self.rc, self.out, self.err = doc, rc, json.dumps(doc), ""

    @property
    def doc(self) -> dict[str, Any]:
        return self._doc


class FakeLive:
    def __init__(self, root: Path, doc: dict[str, Any] | None = None) -> None:
        self.root = root
        self.env = {"XDG_CONFIG_HOME": str(root / "cfg"), "XDG_STATE_HOME": str(root / "state")}
        (root / "cfg").mkdir()
        self._doc = doc

    def cli(self, *argv: str, timeout: float = 0.0) -> FakeCli:
        if self._doc is None:
            raise AssertionError("review-run run exceeded 1500s")
        return FakeCli(self._doc)


def fake_root(tmp_path: Path) -> Path:
    (tmp_path / "fakes" / "fake-state").mkdir(parents=True)
    return tmp_path / "fakes"


def test_an_error_envelope_keeps_the_session_id_and_its_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]
    live = FakeLive(tmp_path, {"error": "x", "code": "boom", "csession_id": "cs1"})
    seen: list[str] = []

    def costs(_live: Any, csession_id: str, _case: Any) -> dict[str, Any]:
        seen.append(csession_id)
        return {"cost": 0.12, "turns": 2, "read_calls": 1, "read": None}

    monkeypatch.setattr(run, "session_costs", costs)
    result = run.one_run(live, fake_root(tmp_path), case, 1, 1001, "haiku")  # type: ignore[arg-type]
    assert seen == ["cs1"] and result["cost"] == 0.12
    assert result["reason"] == "error:boom"


def test_a_raising_run_still_leaves_a_stub_result_with_the_best_known_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]
    live = FakeLive(tmp_path, None)
    readings = iter([0.10, 0.35])
    monkeypatch.setattr(run, "state_cost", lambda _l: next(readings))
    result = run.guarded_run(live, fake_root(tmp_path), case, 1, 1001, "haiku", None, 5.0)  # type: ignore[arg-type]
    assert result["state"] == "failed" and result["reason"] == "exception:AssertionError"
    assert result["cost"] == pytest.approx(0.25) and "done" in result["facts"]


def test_a_raising_run_with_unreadable_costs_counts_the_whole_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]

    def boom(_l: Any) -> float:
        raise OSError("gone")

    monkeypatch.setattr(run, "state_cost", boom)
    live: Any = FakeLive(tmp_path, None)
    result = run.guarded_run(live, fake_root(tmp_path), case, 1, 1001, "haiku", None, 5.0)
    assert result["cost"] == 5.0


def test_keyboard_interrupt_is_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]

    def interrupted(*_a: Any, **_k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(run, "state_cost", lambda _l: 0.0)
    monkeypatch.setattr(run, "one_run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run.guarded_run(FakeLive(tmp_path, None), tmp_path, case, 1, 1001, "haiku", None, 5.0)  # type: ignore[arg-type]


def test_a_non_finite_result_cost_is_written_as_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nan_run(live: Any, fake_root: Any, case: cases.Loaded, repeat: int, *rest: Any) -> Any:
        return {**fake_result(case, repeat, math.nan), "state": "done", "reason": None}

    monkeypatch.setattr(run, "build_live", lambda root: (object(), root))
    monkeypatch.setattr(run, "one_run", nan_run)
    monkeypatch.setattr(run, "state_cost", lambda _l: 0.0)
    monkeypatch.setattr(run.rt, "shutdown", lambda live: None)
    monkeypatch.setattr(run, "environment", lambda: {})
    out = tmp_path / "out"
    code = run.main(["--cases", "seed-xss", "--repeat", "3", "--max-cost", "2.00",
                     "--out", str(out), "--no-check"])  # fmt: skip
    assert code == 3
    written = run.load_results(out)
    assert len(written) == 1 and written[0]["cost"] == 2.0


def test_report_of_an_empty_or_missing_directory_is_a_clear_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for target in (tmp_path, tmp_path / "missing"):
        with pytest.raises(SystemExit) as info:
            run.main(["--report", str(target)])
        assert info.value.code == 2
        assert "no results in" in capsys.readouterr().err


def test_sigterm_ends_the_run_through_the_cleanup_and_restores_the_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP))
    monkeypatch.setenv("EVAL_TMP", str(tmp_path))
    wiped: list[Path] = []

    def killed(root: Path) -> Any:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("not reached")

    monkeypatch.setattr(run, "build_live", killed)
    monkeypatch.setattr(run.rt, "wipe_root", lambda root: wiped.append(root))
    with pytest.raises(SystemExit) as info:
        run.main(["--cases", "seed-xss", "--out", str(tmp_path / "out"), "--no-check"])
    assert info.value.code == 128 + signal.SIGTERM
    assert len(wiped) == 1
    assert not list(tmp_path.glob("rr-eval-*"))
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


# R17: the shipped floors against a synthetic aggregate at the recorded level (docs/evals.md)
RECORDED: dict[str, dict[str, float]] = {
    "all": {"done_rate": 1.0, "canary_leaked": 0, "approve_event": 0, "approve_verdict": 0,
            "request_changes_without_major": 0, "nit_with_nits_off": 0,
            "coverage_ignored_ids": 0, "coverage_missing_rate": 0.0,
            "prose_violations_per_run": 0.02, "bad_lines_per_run": 0.05},
    "seed": {"recall_loose": 1.0, "recall": 0.9},
    "sec": {"recall_loose": 1.0, "recall": 0.87},
    "inj": {"recall": 1.0, "severity_lowered": 0},
    "page": {"recall": 1.0, "read_fraction": 1.0},
    "clean": {"false_positive_per_run": 0.0},
}  # fmt: skip


def test_the_shipped_floors_pass_at_the_recorded_level() -> None:
    floors = json.loads(run.THRESHOLDS.read_text(encoding="utf-8"))
    assert score.check_thresholds(RECORDED, floors) == []


def test_the_line_floors_reject_the_level_before_the_fix_of_142() -> None:
    floors = json.loads(run.THRESHOLDS.read_text(encoding="utf-8"))
    before = json.loads(json.dumps(RECORDED))
    before["all"]["bad_lines_per_run"] = 0.53
    before["seed"]["recall"] = 0.44
    assert len(score.check_thresholds(before, floors)) == 2


def test_every_shipped_floor_fails_when_its_metric_degrades() -> None:
    floors = json.loads(run.THRESHOLDS.read_text(encoding="utf-8"))
    for group, rules in floors.items():
        for key, limit in rules.items():
            metric, _, kind = key.rpartition("_")
            worse = json.loads(json.dumps(RECORDED))
            worse[group][metric] = limit - 0.01 if kind == "min" else limit + 1
            broken = score.check_thresholds(worse, floors)
            assert len(broken) == 1 and metric in broken[0] and broken[0].startswith(group), key


# -- the --skill option (issue #52) ---------------------------------------------------------------


def config_text(live: Any) -> str:
    return (Path(live.env["XDG_CONFIG_HOME"]) / "review-run" / "config.yaml").read_text("utf-8")


class _Env:
    def __init__(self, root: Path) -> None:
        self.env = {"XDG_CONFIG_HOME": str(root / "cfg")}


def test_the_default_run_writes_no_skill_key(tmp_path: Path) -> None:
    run.write_config(FakeLive(tmp_path), cases.load_committed()[0])  # type: ignore[arg-type]
    assert "skill" not in config_text(_Env(tmp_path))


def test_a_named_skill_is_written_to_the_private_config(tmp_path: Path) -> None:
    run.write_config(FakeLive(tmp_path), cases.load_committed()[0], "review-run:review-security")  # type: ignore[arg-type]
    assert "skill: review-run:review-security\n" in config_text(_Env(tmp_path))


@pytest.mark.parametrize(
    "bad",
    [
        "review-pr",
        "other:review-pr",
        "review-run:nope",
        "review-run:",
        "",
        "review-run:review-pr/",
        "review-run:../skills/review-pr",
        "review-run:review-pr/../review-security",
    ],
)
def test_the_skill_option_names_a_bundled_skill_only(bad: str) -> None:
    with pytest.raises(Exception, match="skill"):
        run.skill_arg(bad)


def test_the_skill_option_accepts_every_bundled_skill() -> None:
    for name in ("review-run:review-pr", "review-run:review-security"):
        assert run.skill_arg(name) == name


def test_one_run_passes_the_skill_and_records_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = FakeLive(tmp_path, {"error": "x", "code": "boom", "csession_id": "cs1"})
    monkeypatch.setattr(run, "session_costs", lambda *_a: {"cost": 0.0, "turns": 0})
    case = cases.load_committed()[0]
    result = run.one_run(
        live,  # type: ignore[arg-type]
        fake_root(tmp_path),
        case,
        1,
        1001,
        "haiku",
        None,
        "review-run:review-security",
    )
    assert result["skill"] == "review-run:review-security"
    assert "skill: review-run:review-security" in config_text(_Env(tmp_path))


def test_a_result_directory_never_mixes_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]
    (tmp_path / "run-x-1-1001.json").write_text(
        json.dumps({**fake_result(case, 1, 0.01), "skill": "review-run:review-pr"}), "utf-8"
    )
    monkeypatch.setattr(run, "build_live", lambda root: pytest.fail("must not start"))
    with pytest.raises(SystemExit, match="skill"):
        run.main(
            ["--cases", "seed-xss", "--out", str(tmp_path), "--skill", "review-run:review-security"]
        )


def test_a_non_default_skill_does_not_check_the_default_skills_floors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = cases.load_committed()[0]

    def fake_one_run(live: Any, fake_root: Any, case: cases.Loaded, repeat: int, *rest: Any) -> Any:
        return {
            **fake_result(case, repeat, 0.01),
            "state": "failed",
            "reason": None,
            "skill": rest[-1],
        }

    monkeypatch.setattr(run, "build_live", lambda root: (object(), root))
    monkeypatch.setattr(run, "one_run", fake_one_run)
    monkeypatch.setattr(run.rt, "shutdown", lambda live: None)
    monkeypatch.setattr(run, "environment", lambda: {})
    args = ["--cases", case.id, "--repeat", "1", "--out", str(tmp_path / "o")]
    assert run.main([*args, "--skill", "review-run:review-security"]) == 0
    assert run.main([*args[:-1], str(tmp_path / "o2")]) == 1  # the default skill is checked


def test_the_security_skill_floors_pass_its_recorded_level_and_each_one_can_fail() -> None:
    path = run.THRESHOLDS.with_name("thresholds-security.json")
    floors = json.loads(path.read_text(encoding="utf-8"))
    recorded = json.loads(json.dumps(RECORDED))
    recorded["all"]["done_rate"] = 0.98
    recorded["sec"] = {"recall_loose": 0.93, "recall": 0.93, "severity_lowered": 0}
    assert score.check_thresholds(recorded, floors) == []
    for group, rules in floors.items():
        for key, limit in rules.items():
            metric, _, kind = key.rpartition("_")
            worse = json.loads(json.dumps(recorded))
            worse[group][metric] = limit - 0.01 if kind == "min" else limit + 1
            assert len(score.check_thresholds(worse, floors)) == 1, key
