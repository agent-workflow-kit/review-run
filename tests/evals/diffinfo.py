"""Read the plain unified diffs of the fixtures: paths, counts and changed line numbers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class FileInfo:
    path: str
    status: str  # added or modified
    additions: int = 0
    deletions: int = 0
    right: set[int] = field(default_factory=lambda: set())  # added lines (new numbering)
    left: set[int] = field(default_factory=lambda: set())  # removed lines (old numbering)
    #: added new-file line -> its 1-based position among the lines of the file's section (what a
    #: reader of the per-file input file counts, with or without the fence line before it)
    position: dict[int, int] = field(default_factory=lambda: {})


def parse_diff(diff: str) -> list[FileInfo]:
    """The files of a diff made by ``fixture_src`` (a/ and b/ prefixes, no renames, no binaries)."""
    files: list[FileInfo] = []
    current: FileInfo | None = None
    old = new = 0
    in_hunk = False
    pos = 0
    for line in diff.split("\n"):
        pos += 1
        if line.startswith("diff --git a/"):
            pos = 1
            path = line[len("diff --git a/") :].split(" b/", 1)[0]
            current = FileInfo(path, "modified")
            files.append(current)
            in_hunk = False
        elif current is None:
            continue
        elif not in_hunk and line.startswith("new file mode"):
            current.status = "added"
        elif match := _HUNK.match(line):
            old, new = int(match.group(1)), int(match.group(2))
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            current.right.add(new)
            current.position[new] = pos
            current.additions += 1
            new += 1
        elif in_hunk and line.startswith("-"):
            current.left.add(old)
            current.deletions += 1
            old += 1
        elif in_hunk and line.startswith(" "):
            old += 1
            new += 1
    return files
