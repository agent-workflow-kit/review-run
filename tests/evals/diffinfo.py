"""Read the plain unified diffs of the fixtures: paths, counts and changed line numbers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_QUOTED_HEADER = re.compile(r'^diff --git "a/((?:[^"\\]|\\.)*)"')
_ESCAPES = {"t": 9, "n": 10, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11, '"': 34, "\\": 92}


def _unquote(text: str) -> str:
    """The inside of a git-quoted path (C escapes and octal bytes), decoded as UTF-8."""
    out = bytearray()
    i = 0
    while i < len(text):
        c = text[i]
        if c != "\\" or i + 1 >= len(text):
            out += c.encode("utf-8")
            i += 1
        elif text[i + 1] in "01234567":
            j = i + 1
            while j < len(text) and j < i + 4 and text[j] in "01234567":
                j += 1
            out.append(int(text[i + 1 : j], 8) & 0xFF)
            i = j
        else:
            out.append(_ESCAPES.get(text[i + 1], ord(text[i + 1])))
            i += 2
    return out.decode("utf-8", errors="replace")


def _path_of(text: str, prefix: str) -> str | None:
    """The path in ``text`` after ``prefix`` (``b/`` or none), quoted or plain; a trailing tab
    (git's mark for a path with spaces) is dropped. None for ``/dev/null``."""
    text = text.rstrip("\r")
    if text.startswith('"'):
        end = text.rfind('"')
        inner = _unquote(text[1:end])
        return inner[len(prefix) :] if inner.startswith(prefix) else inner
    text = text.split("\t", 1)[0]
    if text == "/dev/null":
        return None
    return text[len(prefix) :] if text.startswith(prefix) else text


def _header_path(line: str) -> str:
    """The path of a ``diff --git`` line: refined later by ``rename to`` and ``+++``."""
    if match := _QUOTED_HEADER.match(line):
        return _unquote(match.group(1))
    rest = line[len("diff --git a/") :]
    start = 0
    while (i := rest.find(" b/", start)) != -1:
        if rest[:i] == rest[i + 3 :]:  # a path that did not change: both sides are equal
            return rest[:i]
        start = i + 1
    return rest.split(" b/", 1)[0]


@dataclass
class FileInfo:
    path: str
    status: str  # added or modified
    additions: int = 0
    deletions: int = 0
    right: set[int] = field(default_factory=lambda: set())  # added lines (new numbering)
    left: set[int] = field(default_factory=lambda: set())  # removed lines (old numbering)
    #: every line a hunk shows on each side (context and changed): where a ``start_line`` may sit
    right_shown: set[int] = field(default_factory=lambda: set())
    left_shown: set[int] = field(default_factory=lambda: set())
    #: added new-file line -> its 1-based position among the lines of the file's section (what a
    #: reader of the per-file input file counts, with or without the fence line before it)
    position: dict[int, int] = field(default_factory=lambda: {})


def parse_diff(diff: str) -> list[FileInfo]:
    """The files of a git unified diff (a/ and b/ prefixes). The path is the ``+++ b/`` line, or
    ``rename to``, so renames and paths with spaces or quotes are right; a binary file has no
    line sets."""
    files: list[FileInfo] = []
    current: FileInfo | None = None
    old = new = 0
    in_hunk = False
    pos = 0
    for line in diff.split("\n"):
        pos += 1
        if line.startswith("diff --git a/") or line.startswith('diff --git "a/'):
            pos = 1
            current = FileInfo(_header_path(line), "modified")
            files.append(current)
            in_hunk = False
        elif current is None:
            continue
        elif not in_hunk and line.startswith("rename to "):
            current.path = _path_of(line[len("rename to ") :], "") or current.path
        elif not in_hunk and line.startswith("+++ "):
            current.path = _path_of(line[4:], "b/") or current.path
        elif not in_hunk and line.startswith("new file mode"):
            current.status = "added"
        elif match := _HUNK.match(line):
            old, new = int(match.group(1)), int(match.group(2))
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            current.right.add(new)
            current.right_shown.add(new)
            current.position[new] = pos
            current.additions += 1
            new += 1
        elif in_hunk and line.startswith("-"):
            current.left.add(old)
            current.left_shown.add(old)
            current.deletions += 1
            old += 1
        elif in_hunk and line.startswith(" "):
            current.left_shown.add(old)
            current.right_shown.add(new)
            old += 1
            new += 1
    return files
