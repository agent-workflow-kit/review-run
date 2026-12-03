"""How much of each input file the model's Read calls returned (paging measure, issue #43).

Pure functions on the session's stream-json objects: a ``Read`` tool use of an input file
(``.../inputs/<n>/f0001.patch`` or ``f0001-2.patch``) and the numbered lines (``<n>`` TAB text)
its tool result returned. The count is of lines actually returned, not requested, so a Read that
the tool cut short counts only for what came back.
"""

from __future__ import annotations

import re
from typing import Any

_INPUT = re.compile(r"/inputs/[0-9]+/(f[0-9]{4}(?:-[0-9]+)?\.patch)$")
_NUMBERED = re.compile(r"^([0-9]+)\t", re.MULTILINE)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict)  # pyright: ignore
        )
    return ""


def read_lines(stream: list[dict[str, Any]]) -> dict[str, set[int]]:
    """``{input file name: line numbers returned by Read}`` over the whole stream."""
    wanted: dict[str, str] = {}  # tool_use id -> input file name
    got: dict[str, set[int]] = {}
    for item in stream:
        message = item.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Read":
                path = (block.get("input") or {}).get("file_path")
                match = _INPUT.search(path) if isinstance(path, str) else None
                if match:
                    wanted[str(block.get("id"))] = match.group(1)
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id")) in wanted:
                name = wanted[str(block["tool_use_id"])]
                numbers = {int(m.group(1)) for m in _NUMBERED.finditer(_text(block.get("content")))}
                got.setdefault(name, set()).update(numbers)
    return got


def coverage(stream: list[dict[str, Any]], totals: dict[str, int]) -> dict[str, Any]:
    """Per input file ``{name: fraction of its lines returned}`` and the overall fraction.
    ``totals`` maps each input file name to its line count (fence lines included)."""
    got = read_lines(stream)
    per = {
        name: round(len({n for n in got.get(name, set()) if 1 <= n <= total}) / total, 4)
        for name, total in sorted(totals.items())
        if total > 0
    }
    whole = sum(totals.values())
    seen = sum(len({n for n in got.get(k, set()) if 1 <= n <= t}) for k, t in totals.items())
    return {"per_file": per, "fraction": round(seen / whole, 4) if whole else None}
