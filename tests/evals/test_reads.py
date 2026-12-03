"""The Read-coverage measure (issue #43): synthetic streams, no model."""

# ruff: noqa: E501

from __future__ import annotations

from typing import Any

from tests.evals import reads

BASE = "/x/sessions/cs-1/inputs/1/"


def use(ident: str, name: str) -> dict[str, Any]:
    return {"message": {"content": [{"type": "tool_use", "id": ident, "name": "Read",
                                     "input": {"file_path": BASE + name}}]}}  # fmt: skip


def result(ident: str, first: int, last: int) -> dict[str, Any]:
    text = "\n".join(f"{n}\tline {n}" for n in range(first, last + 1))
    return {
        "message": {"content": [{"type": "tool_result", "tool_use_id": ident, "content": text}]}
    }


def test_union_of_returned_lines_over_total() -> None:
    stream = [use("a", "f0001.patch"), result("a", 1, 40), use("b", "f0001.patch"),
              result("b", 30, 80)]  # fmt: skip
    out = reads.coverage(stream, {"f0001.patch": 100})
    assert out == {"per_file": {"f0001.patch": 0.8}, "fraction": 0.8}


def test_two_parts_and_an_unread_one() -> None:
    stream = [use("a", "f0001-1.patch"), result("a", 1, 50)]
    out = reads.coverage(stream, {"f0001-1.patch": 50, "f0001-2.patch": 50})
    assert out["per_file"] == {"f0001-1.patch": 1.0, "f0001-2.patch": 0.0}
    assert out["fraction"] == 0.5


def test_other_files_and_other_tools_do_not_count() -> None:
    other = {"message": {"content": [{"type": "tool_use", "id": "c", "name": "Read",
                                      "input": {"file_path": "/x/artifacts/review.json"}}]}}  # fmt: skip
    stream = [other, result("c", 1, 99), use("d", "f0001.patch"), result("d", 1, 10)]
    assert reads.coverage(stream, {"f0001.patch": 10})["fraction"] == 1.0
    assert reads.coverage([other, result("c", 1, 99)], {"f0001.patch": 10})["fraction"] == 0.0


def test_lines_beyond_the_file_and_text_blocks_are_handled() -> None:
    block = {"message": {"content": [{"type": "tool_result", "tool_use_id": "a",
                                      "content": [{"type": "text", "text": "1\tx\n2\ty\n500\tz"}]}]}}  # fmt: skip
    stream = [use("a", "f0001.patch"), block]
    assert reads.coverage(stream, {"f0001.patch": 4})["fraction"] == 0.5
