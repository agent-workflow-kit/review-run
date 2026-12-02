"""A pull request that is closed or merged while its review runs (issue #25 extra, #42 note for #21).

``prefetch.show_facts`` (the end-head read of finalize) deliberately skips the state check. This
file shows it against the real forgectl: a review launched on an open pull request ends ``done``
with an honest ``head_moved`` after the PR was closed (and, separately, merged), and a new ``run``
on such a PR is refused ``not_open``.

Outward effects, all in the private fixture repository and only there: two short-lived branches
and two pull requests per case, created through the GitHub API with the copied login. The closed
case is closed, the merged case is merged INTO A THROWAWAY BASE BRANCH, never into ``main``
(asserted before the merge call). The branches are deleted at the end; the PRs stay as closed or
merged records. Nothing is posted to any other repository, no review or comment is ever posted,
and no fork is made. Billed: two haiku sessions (a few cents).
"""

# ruff: noqa: E501

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import warnings
from collections.abc import Iterator
from typing import Any

import pytest

from tests.live import rt_harness as rt

OBSERVED: dict[str, Any] = {}


def note(key: str, value: Any) -> None:
    OBSERVED[key] = value
    print(f"OBSERVED {key}: {json.dumps(value, sort_keys=True)}")


class Fixture:
    def __init__(self, live: rt.Live) -> None:
        self.live = live
        self.repo = rt.repo_id_of(live.pr).removeprefix("github.com/")
        self.branches: list[str] = []

    def gh(self, method: str, path: str, **fields: Any) -> dict[str, Any]:
        argv = ["gh", "api", "-X", method, f"repos/{self.repo}/{path}"]
        for key, value in fields.items():
            argv += ["-f" if isinstance(value, str) else "-F", f"{key}={value}"]
        done = self.live.tool(*argv)
        assert done.returncode == 0, (method, path, done.stderr.decode()[:300])
        out = done.stdout.decode().strip()
        return json.loads(out) if out else {}

    def branch(self, name: str, from_ref: str) -> None:
        sha = self.gh("GET", f"git/ref/heads/{from_ref}")["object"]["sha"]
        self.gh("POST", "git/refs", ref=f"refs/heads/{name}", sha=sha)
        self.branches.append(name)

    def commit_file(self, branch: str, path: str, text: str) -> None:
        self.gh(
            "PUT",
            f"contents/{path}",
            message=f"live: {path}",
            content=base64.b64encode(text.encode()).decode(),
            branch=branch,
        )

    def pr(self, head: str, base: str, title: str) -> int:
        doc = self.gh(
            "POST",
            "pulls",
            title=title,
            head=head,
            base=base,
            body="Throwaway PR of the review-run live suite. Never merge into main.",
        )
        return int(doc["number"])

    def url(self, number: int) -> str:
        return f"https://github.com/{self.repo}/pull/{number}"


def refuse_unless_private_or_allowed(fixture: Fixture) -> None:
    """The suite writes branches and pull requests (and a squash merge into a throwaway base): skip
    unless the repository is private or REVIEW_RUN_LIVE_ALLOW_WRITES=1."""
    if os.environ.get("REVIEW_RUN_LIVE_ALLOW_WRITES") == "1":
        return
    try:
        done = fixture.live.tool("gh", "api", f"repos/{fixture.repo}", "--jq", ".private")
    except subprocess.TimeoutExpired:
        pytest.skip("could not check that the fixture repository is private (timeout)")
    if done.returncode != 0 or done.stdout.decode().strip() != "true":
        pytest.skip(
            f"{fixture.repo} is not confirmed private; this file writes branches and pull requests "
            "there: set REVIEW_RUN_LIVE_ALLOW_WRITES=1 to allow it"
        )


@pytest.fixture(scope="module")
def fx(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Fixture]:
    reason = rt.skip_reason()
    if reason is not None:
        pytest.skip(reason)
    live = rt.make_live(tmp_path_factory.mktemp("rr-live-pr"))
    fixture = Fixture(live)
    try:
        refuse_unless_private_or_allowed(fixture)
    except BaseException:
        rt.shutdown(live)
        raise
    left: list[str] = []
    try:
        yield fixture
    finally:
        try:
            for name in fixture.branches:
                assert name != "main" and not name.startswith("main"), name
                try:
                    done = live.tool(
                        "gh", "api", "-X", "DELETE", f"repos/{fixture.repo}/git/refs/heads/{name}"
                    )
                except subprocess.TimeoutExpired:
                    left.append(f"{name} (timeout)")
                    continue
                if done.returncode != 0:
                    left.append(f"{name} (rc {done.returncode}: {done.stderr.decode()[:120]})")
        finally:
            rt.shutdown(live)
    if left:
        warnings.warn(f"throwaway branches left in {fixture.repo}: {left}", stacklevel=1)
    assert not left, f"throwaway branches left in {fixture.repo}: {left}"


PY = "def twice(x):\n    return x * 2\n\n\ndef half(x):\n    return x / 2\n"


def make_case(fx: Fixture, kind: str, base: str) -> tuple[int, str]:
    stamp = str(int(time.time()))
    head = f"live-{kind}-{stamp}"
    fx.branch(head, base)
    fx.commit_file(head, f"live_{kind}_{stamp}.py", PY)
    number = fx.pr(head, base, f"Live {kind} case {stamp}")
    return number, fx.url(number)


def facts(fx: Fixture, url: str) -> dict[str, Any]:
    done = fx.live.tool("forgectl", "show", url, "--json")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def review_while(fx: Fixture, url: str, act: Any, label: str) -> dict[str, Any]:
    started = fx.live.cli("run", "--json", "--no-wait", "--model", rt.MODEL, url)
    assert started.rc == 0, (started.rc, started.out, started.err)
    run_id = started.doc["run_id"]
    act()
    waited = fx.live.cli("wait", "--json", run_id, timeout=600)
    fx.live.record_costs(label)
    note(
        f"{label}_wait",
        {"rc": waited.rc, "state": waited.doc.get("state"), "reason": waited.doc.get("reason")},
    )
    return waited.doc


def check_done(doc: dict[str, Any], head_sha: str) -> None:
    assert (doc["state"], doc["exit_code"]) == ("done", 0), doc
    summary = doc["summary"]
    note("summary_head_moved", summary.get("head_moved"))
    assert summary.get("head_moved") is False
    assert doc["anchor"]["head_sha"] == head_sha


def test_a_pr_closed_during_the_review_still_finalizes(fx: Fixture) -> None:
    number, url = make_case(fx, "closed", "main")
    before = facts(fx, url)
    assert before["state"] == "open"

    def close() -> None:
        fx.gh("PATCH", f"pulls/{number}", state="closed")

    doc = review_while(fx, url, close, "pr_closed")
    after = facts(fx, url)
    note(
        "closed_forgectl_state",
        {"state": after["state"], "head_is_anchor": after["head"]["sha"] == before["head"]["sha"]},
    )
    assert after["state"] == "closed"
    check_done(doc, before["head"]["sha"])
    refused = fx.live.cli("run", "--json", "--dry-run", url)
    note(
        "run_on_closed",
        {"rc": refused.rc, "error": json.loads(refused.out).get("error") if refused.out else None},
    )
    assert refused.rc == 20
    error = json.loads(refused.out)["error"]
    assert error["reason"] == "not_open", error
    assert error["details"]["state"] == "closed", error
    assert error["tool"] == "forgectl", error


def test_a_pr_merged_into_a_throwaway_base_during_the_review_still_finalizes(fx: Fixture) -> None:
    stamp = str(int(time.time()))
    base = f"live-base-{stamp}"
    assert base != "main"
    fx.branch(base, "main")
    number, url = make_case(fx, "merged", base)
    before = facts(fx, url)

    def merge() -> None:
        pr = fx.gh("GET", f"pulls/{number}")
        assert pr["base"]["ref"] == base and pr["base"]["ref"] != "main", (
            "refusing to merge into a non-throwaway base"
        )
        fx.gh("PUT", f"pulls/{number}/merge", merge_method="squash")

    doc = review_while(fx, url, merge, "pr_merged")
    after = facts(fx, url)
    note(
        "merged_forgectl_state",
        {
            "state": after["state"],
            "merged_head_sha_present": bool(after.get("merged_head_sha")),
            "head_is_anchor": after["head"]["sha"] == before["head"]["sha"],
        },
    )
    assert after["state"] == "merged"
    assert after.get("merged_head_sha"), after
    check_done(doc, before["head"]["sha"])
    refused = fx.live.cli("run", "--json", "--dry-run", url)
    note(
        "run_on_merged",
        {"rc": refused.rc, "error": json.loads(refused.out).get("error") if refused.out else None},
    )
    assert refused.rc == 20
    error = json.loads(refused.out)["error"]
    assert error["reason"] == "not_open", error
    assert error["details"]["state"] == "merged", error
    assert error["tool"] == "forgectl", error
