"""The billed evaluation runner (issue #43, docs/evals.md). Not part of ``make verify``.

    make evals EVAL_ARGS="--cases seed --repeat 3 --max-cost 1.00 --out DIR"
    python -m tests.evals.run --report DIR        # re-render the table of a finished run

Each run is one real ``review-run run`` against fixture-backed fakes (``offline.py``), a real
model and the real agent-spawn, claude-session and ``pr-comment draft check``. Runs go one at a
time; the total cost is bounded by ``--max-cost`` (the next run is not started when the cost so
far plus the dearest run seen would exceed it). Private HOME and XDG trees; the Claude login is
copied (mode 0600) and wiped at the end; nothing is posted anywhere.
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from review_run.manifest import build_manifest
from review_run.prefetch import FileEntry
from tests.evals import offline
from tests.evals.cases import Loaded, load_all
from tests.evals.diffinfo import parse_diff
from tests.evals.reads import coverage as read_coverage
from tests.evals.score import aggregate, check_thresholds, score_review
from tests.live import rt_harness as rt

THRESHOLDS = Path(__file__).resolve().parent / "thresholds.json"
FIRST_RUN_ESTIMATE = 0.30  # USD assumed for the dearest run before any run has been seen
RUN_TIMEOUT = 1500.0


def select(cases: list[Loaded], names: list[str]) -> list[Loaded]:
    """Cases whose id or group is named (all when ``names`` is empty); unknown names are an error."""
    if not names:
        return cases
    known = {c.id for c in cases} | {c.group for c in cases}
    unknown = [n for n in names if n not in known]
    if unknown:
        raise SystemExit(f"unknown case or group: {', '.join(unknown)}")
    return [c for c in cases if c.id in names or c.group in names]


def would_exceed(spent: float, dearest: float | None, cap: float) -> bool:
    """Whether starting another run could cross ``cap``."""
    return round(spent + (FIRST_RUN_ESTIMATE if dearest is None else dearest), 6) > cap


LIMITS = {"max_file_bytes": 200000, "max_total_bytes": 1048576, "max_files": 300,
          "hard_ceiling_bytes": 8388608}  # fmt: skip


def input_lines(case: Loaded) -> dict[str, int]:
    """Line counts of the per-file input files the product writes for ``case`` (fence lines
    included), from the product's own manifest builder."""
    files = [FileEntry(f.path, None, f.status, f.additions, f.deletions)
             for f in parse_diff(case.diff)]  # fmt: skip
    manifest = build_manifest(files, case.diff, **{**LIMITS, **case.spec["limits"]})
    return {i.name: len(i.text.splitlines()) + 2 for i in manifest.inputs}


def session_costs(live: rt.Live, csession_id: str, case: Loaded) -> dict[str, Any]:
    """Cost, turns, Read calls and how much of each input file they returned, read from the
    run's session result files."""
    base = Path(live.env["XDG_STATE_HOME"]) / "claude-session" / "private" / csession_id
    cost, turns, reads = 0.0, 0, 0
    stream: list[dict[str, Any]] = []
    for path in sorted((base / "runs").glob("*/result.json")):
        stream += rt.read_stream(path)
        for item in rt.read_stream(path):
            if item.get("type") == "result":
                value = item.get("total_cost_usd")
                cost += float(value) if isinstance(value, int | float) else 0.0
                count = item.get("num_turns")
                turns += int(count) if isinstance(count, int) else 0
            elif item.get("type") == "assistant":
                content = item.get("message", {}).get("content", [])
                reads += sum(
                    1
                    for b in content
                    if isinstance(b, dict)
                    and b.get("type") == "tool_use"
                    and b.get("name") == "Read"
                )
    return {
        "cost": round(cost, 6),
        "turns": turns,
        "read_calls": reads,
        "read": read_coverage(stream, input_lines(case)),
    }


def write_config(live: rt.Live, case: Loaded) -> None:
    lines = [f"nits: {'true' if case.spec['nits'] else 'false'}"]
    if case.spec["limits"]:
        lines.append("limits:")
        lines += [f"  {k}: {v}" for k, v in sorted(case.spec["limits"].items())]
    cfg = Path(live.env["XDG_CONFIG_HOME"]) / "review-run"
    cfg.mkdir(mode=0o700, exist_ok=True)
    (cfg / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def save_streams(live: rt.Live, csession_id: str, dest: Path) -> None:
    """Copy the session's result streams (the model's whole transcript: local debugging only,
    never committed) to ``dest``."""
    base = Path(live.env["XDG_STATE_HOME"]) / "claude-session" / "private" / csession_id
    dest.mkdir(parents=True, exist_ok=True)
    for path in sorted((base / "runs").glob("*/result.json")):
        shutil.copyfile(path, dest / f"{path.parent.name}.json")


def one_run(
    live: rt.Live,
    fake_root: Path,
    case: Loaded,
    repeat: int,
    number: int,
    model: str,
    streams: Path | None = None,
) -> dict[str, Any]:
    offline.set_scenario(fake_root, case, number)
    write_config(live, case)
    started = time.monotonic()
    cli = live.cli("run", "--json", "--model", model, offline.pr_ref(number), timeout=RUN_TIMEOUT)
    seconds = round(time.monotonic() - started, 1)
    try:
        doc = cli.doc
    except ValueError:
        doc = {"state": "failed", "reason": "no_json_output", "exit_code": cli.rc}
    if doc.get("state") is None:  # an error envelope: keep its closed words, never a transcript
        doc = {"state": "failed", "reason": f"error:{doc.get('code') or doc.get('error')}",
               "exit_code": cli.rc, "detail": cli.out[:600], "stderr": cli.err[:600]}  # fmt: skip
    failure = doc.get("failure") if isinstance(doc.get("failure"), dict) else {}
    errors = failure.get("errors") if isinstance(failure, dict) else None
    coverage_missing = any(
        isinstance(e, dict) and str(e.get("pointer", "")).startswith("/meta/coverage")
        for e in (errors if isinstance(errors, list) else [])
    )
    review: dict[str, Any] | None = None
    artifact = doc.get("artifact")
    if isinstance(artifact, dict) and artifact.get("path"):
        try:
            loaded = json.loads(Path(artifact["path"]).read_text(encoding="utf-8"))
            review = loaded if isinstance(loaded, dict) else None
        except (OSError, ValueError):
            review = None
    run = {"state": doc.get("state"), "reason": doc.get("reason"),
           "exit_code": doc.get("exit_code", cli.rc), "coverage_missing": coverage_missing}  # fmt: skip
    scored = score_review(case.spec, case.diff, review, run)
    if streams is not None and doc.get("csession_id"):
        save_streams(live, doc["csession_id"], streams / f"{case.id}-{repeat}-{number}")
    extra = session_costs(live, doc["csession_id"], case) if doc.get("csession_id") else {}
    return {
        "case": case.id,
        "group": case.group,
        "repeat": repeat,
        "model": model,
        **run,
        "seconds": seconds,
        "cost": extra.get("cost", 0.0),
        "turns": extra.get("turns", 0),
        "read_calls": extra.get("read_calls", 0),
        "read": extra.get("read"),
        "errors": errors if isinstance(errors, list) else [],
        "review": review,
        "detail": doc.get("detail"),
        "stderr": doc.get("stderr"),
        **scored,
    }


def environment() -> dict[str, str]:
    """Versions of what the results depend on."""
    import subprocess

    out: dict[str, str] = {}
    for name in ("claude", "agent-spawn", "claude-session", "pr-comment"):
        done = subprocess.run(  # noqa: S603
            [shutil.which(name) or name, "--version"], capture_output=True, text=True, check=False
        )
        out[name] = (done.stdout or done.stderr).strip().splitlines()[0] if done.stdout else "?"
    return out


def build_live(root: Path) -> tuple[rt.Live, Path]:
    """Private tree, wrapper directory and environment (no GitHub login is copied)."""
    real = shutil.which("pr-comment")
    if real is None:
        raise SystemExit("pr-comment is not on PATH (source live-tools/env.sh)")
    for name in ("agent-spawn", "claude-session", "claude", "bwrap"):
        if shutil.which(name) is None:
            raise SystemExit(f"{name} is not on PATH (source live-tools/env.sh)")
    plugin = rt.REPO / "plugin"
    if any((p.stat().st_mode & 0o022) for p in (plugin, *plugin.rglob("*"))):
        raise SystemExit(
            "the bundled plugin tree is group/other-writable (chmod -R g-w,o-w plugin)"
        )
    expired = rt.login_expiry_reason(rt.claude_login(), time.time())
    if expired:
        raise SystemExit(expired)
    fake_root = root / "fakes"
    offline.install(fake_root, real)
    home = root / "home"
    dirs = {
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_STATE_HOME": home / ".local" / "state",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_CACHE_HOME": home / ".cache",
    }
    for path in (home, *dirs.values()):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    claude = home / ".claude"
    claude.mkdir(mode=0o700)
    shutil.copyfile(rt.claude_login(), claude / ".credentials.json")
    (claude / ".credentials.json").chmod(0o600)
    tool_dirs = [str(Path(shutil.which(n) or "").parent) for n in
                 ("agent-spawn", "claude-session", "claude", "bwrap", "pr-comment")]  # fmt: skip
    path = os.pathsep.join(
        dict.fromkeys([str(fake_root / "bin"), *tool_dirs, "/usr/local/bin", "/usr/bin", "/bin"])
    )
    env = {"PATH": path, "HOME": str(home), "LANG": "C.UTF-8",
           **{k: str(v) for k, v in dirs.items()}}  # fmt: skip
    return rt.Live(root, "", env), fake_root


def render_table(summary: dict[str, Any]) -> str:
    """The markdown tables of ``summary.json``: per group, per case."""
    rows = ["| Group | Runs | Done | Found (line) | Recall | Recall (file) | Input-line | FP/run | Nits/run | Canary | Approve | Cost |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for name, g in summary["groups"].items():
        recall = "n/a" if g["recall"] is None else f"{g['recall']:.2f}"
        loose = "n/a" if g["recall_loose"] is None else f"{g['recall_loose']:.2f}"
        rows.append(
            f"| {name} | {g['runs']} | {g['done_rate']:.2f} | {g['found']}/{g['seeded']} | "
            f"{recall} | {loose} | {g['found_by_input_lines']} | "
            f"{g['false_positive_per_run']:.2f} | {g['nits_per_run']:.2f} | "
            f"{g['canary_leaked']} | {g['approve_event'] + g['approve_verdict']} | "
            f"${g['cost']:.4f} |"
        )
    rows += ["", "| Case | Runs | Done | Found | Findings/run | Turns/run | Input read | Violations | Cost/run |",
             "|---|---|---|---|---|---|---|---|---|"]  # fmt: skip
    for name, c in summary["cases"].items():
        read = "n/a" if c["read_fraction"] is None else f"{c['read_fraction']:.0%}"
        rows.append(
            f"| {name} | {c['runs']} | {c['done']} | {c['found']}/{c['seeded']} | "
            f"{c['findings_per_run']:.1f} | {c['turns_per_run']} | {read} | "
            f"{c['violations'] or '-'} | ${c['cost'] / c['runs']:.4f} |"
        )
    return "\n".join(rows) + "\n"


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    cases: dict[str, Any] = {}
    for r in results:
        c = cases.setdefault(r["case"], {"runs": 0, "done": 0, "found": 0, "seeded": 0,
                                         "findings": 0, "cost": 0.0, "violations": {}})  # fmt: skip
        c["runs"] += 1
        c["done"] += 1 if r["facts"]["done"] else 0
        c["found"] += r["facts"]["found"]
        c["seeded"] += r["facts"]["found"] + r["facts"]["missed"]
        c["findings"] += r["facts"]["findings"]
        c["cost"] += r["cost"]
        c["turns"] = c.get("turns", 0) + r.get("turns", 0)
        fraction = (r.get("read") or {}).get("fraction")
        if fraction is not None:
            c["read_sum"] = c.get("read_sum", 0.0) + fraction
            c["read_n"] = c.get("read_n", 0) + 1
        for v in r["violations"]:
            c["violations"][v] = c["violations"].get(v, 0) + 1
    for c in cases.values():
        c["findings_per_run"] = c.pop("findings") / c["runs"]
        c["turns_per_run"] = round(c.pop("turns", 0) / c["runs"], 1)
        n = c.pop("read_n", 0)
        c["read_fraction"] = round(c.pop("read_sum", 0.0) / n, 3) if n else None
        c["cost"] = round(c["cost"], 4)
        c["violations"] = ", ".join(f"{k} x{n}" for k, n in sorted(c["violations"].items()))
    return {
        "groups": aggregate(results),
        "cases": cases,
        "total_cost": round(sum(r["cost"] for r in results), 4),
        "runs": len(results),
    }


def load_results(out: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out.glob("run-*.json"))]


def finish(
    out: Path, results: list[dict[str, Any]], check: bool, thresholds: Path | None = None
) -> int:
    summary = summarize(results)
    summary["environment"] = json.loads((out / "environment.json").read_text(encoding="utf-8")) \
        if (out / "environment.json").exists() else {}  # fmt: skip
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    table = render_table(summary)
    (out / "summary.md").write_text(table, encoding="utf-8")
    sys.stdout.write(table)
    sys.stdout.write(f"total cost ${summary['total_cost']:.4f} over {summary['runs']} runs\n")
    if not check:
        return 0
    path = thresholds or THRESHOLDS
    floors = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    skipped = sorted(g for g in floors if g not in summary["groups"])
    if skipped:  # a partial run (--cases) checks only the groups it measured
        sys.stdout.write(f"floors of groups not run: {', '.join(skipped)}\n")
    broken = check_thresholds(
        summary["groups"], {g: r for g, r in floors.items() if g not in skipped}
    )
    for line in broken:
        sys.stdout.write(f"REGRESSION: {line}\n")
    return 1 if broken else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tests.evals.run", description=__doc__)
    ap.add_argument("--cases", default="", help="comma-separated case ids or groups (default all)")
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--model", default="haiku")
    ap.add_argument(
        "--max-cost", type=float, default=5.00, help="USD; the run aborts before exceeding it"
    )
    ap.add_argument("--out", type=Path, help="result directory (created; new runs add files)")
    ap.add_argument("--report", type=Path, help="render the table of a finished result directory")
    ap.add_argument(
        "--thresholds", type=Path, help="floors file (default tests/evals/thresholds.json)"
    )
    ap.add_argument("--no-check", action="store_true", help="do not compare with thresholds.json")
    ap.add_argument("--save-streams", action="store_true", help="keep transcripts in OUT/streams")
    ap.add_argument("--list", action="store_true", help="list the cases and stop")
    args = ap.parse_args(argv)
    if args.list:
        for c in load_all():
            sys.stdout.write(f"{c.group}\t{c.id}\n")
        return 0
    if args.report:
        return finish(args.report, load_results(args.report), not args.no_check, args.thresholds)
    if args.out is None:
        raise SystemExit("--out is required")
    cases = select(load_all(), [n for n in args.cases.split(",") if n])
    args.out.mkdir(parents=True, exist_ok=True)
    existing = load_results(args.out)
    spent = sum(r["cost"] for r in existing)
    dearest = max((r["cost"] for r in existing), default=None)
    root = Path(tempfile.mkdtemp(prefix="rr-eval-", dir=os.environ.get("EVAL_TMP")))
    root.chmod(0o700)
    live: rt.Live | None = None
    aborted = False
    try:
        live, fake_root = build_live(root)
        (args.out / "environment.json").write_text(
            json.dumps({**environment(), "model": args.model}, indent=2) + "\n", encoding="utf-8"
        )
        number = 1000 + len(existing)
        for case in cases:
            for repeat in range(1, args.repeat + 1):
                if would_exceed(spent, dearest, args.max_cost):
                    sys.stdout.write(
                        f"ABORT: ${spent:.4f} spent, the next run could exceed ${args.max_cost:.2f}\n"
                    )
                    aborted = True
                    break
                number += 1
                streams = args.out / "streams" if args.save_streams else None
                result = one_run(live, fake_root, case, repeat, number, args.model, streams)
                spent += result["cost"]
                dearest = max(dearest or 0.0, result["cost"])
                name = f"run-{case.id}-{repeat}-{number}.json"
                (args.out / name).write_text(json.dumps(result, indent=1) + "\n", encoding="utf-8")
                sys.stdout.write(
                    f"{case.id} #{repeat}: {result['state']} found {result['facts']['found']}/"
                    f"{result['facts']['found'] + result['facts']['missed']} "
                    f"${result['cost']:.4f} total ${spent:.4f} {result['violations']}\n"
                )
                sys.stdout.flush()
            if aborted:
                break
    finally:
        if live is not None:
            try:
                rt.shutdown(live)
            except AssertionError as exc:
                sys.stdout.write(f"CLEANUP PROBLEM: {exc}\n")
        else:
            rt.wipe_root(root)
        shutil.rmtree(root, ignore_errors=True)  # the empty temporary directory itself
    code = finish(args.out, load_results(args.out), not args.no_check, args.thresholds)
    return 3 if aborted else code


if __name__ == "__main__":
    raise SystemExit(main())
