"""A fake ``crontab`` program for the cron tests (issue #38).

``install_fake(tmp_path)`` writes an executable ``crontab`` and ``review-run`` into
``tmp_path/bin`` and returns a ``FakeCrontab``. The table lives in ``bin/table`` (absent: the
user has no crontab). The real crontab is never reachable: the autouse process guard refuses any
program outside the test's directory, and the tests put only ``bin`` on ``PATH``.

Switches (files next to the table): ``fail_write`` (``-`` and ``-r`` exit 1), ``fail_read``
(``-l`` exits 1 with a secret on stderr), ``edit_once`` (its content is appended to the table
after the first read, then the file is removed: another editor), ``edit_always`` (the same on
every read, never removed), ``alter_write`` (``-`` stores a header line before the bytes it was
given: a crontab that normalizes what it keeps).
"""

from __future__ import annotations

import stat
import sys
from dataclasses import dataclass
from pathlib import Path

SCRIPT = """#!{python}
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
table = os.path.join(here, "table")
with open(os.path.join(here, "calls"), "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
arg = sys.argv[1] if len(sys.argv) > 1 else ""
def flag(name):
    return os.path.exists(os.path.join(here, name))
if arg == "-l":
    if flag("fail_read"):
        sys.stderr.write("SECRET-LINE\\n")
        sys.exit(2)
    if not os.path.exists(table):
        sys.stderr.write("no crontab for tester\\n")
        sys.exit(1)
    data = open(table, "rb").read()
    sys.stdout.buffer.write(data)
    edit = os.path.join(here, "edit_once")
    if flag("edit_always"):
        edit = os.path.join(here, "edit_always")
    if os.path.exists(edit):
        extra = open(edit, "rb").read()
        if not flag("edit_always"):
            os.remove(edit)
        with open(table, "ab") as out:
            out.write(extra)
    sys.exit(0)
if arg in ("-", "-r"):
    if flag("fail_write"):
        sys.stderr.write("SECRET-LINE\\n")
        sys.exit(1)
    if arg == "-r":
        if not os.path.exists(table):
            sys.stderr.write("no crontab for tester\\n")
            sys.exit(1)
        os.remove(table)
    else:
        with open(table, "wb") as out:
            if flag("alter_write"):
                out.write(b"# header\\n")
            out.write(sys.stdin.buffer.read())
    sys.exit(0)
sys.exit(64)
"""


@dataclass
class FakeCrontab:
    bin: Path

    @property
    def table_path(self) -> Path:
        return self.bin / "table"

    def table(self) -> bytes | None:
        return self.table_path.read_bytes() if self.table_path.exists() else None

    def set(self, data: bytes) -> None:
        self.table_path.write_bytes(data)

    def flag(self, name: str, content: bytes = b"x") -> None:
        (self.bin / name).write_bytes(content)

    def calls(self) -> list[str]:
        path = self.bin / "calls"
        return path.read_text().splitlines() if path.exists() else []

    @property
    def review_run(self) -> str:
        return str(self.bin / "review-run")


def install_fake(tmp_path: Path) -> FakeCrontab:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("crontab", SCRIPT.format(python=sys.executable)),
        ("review-run", f"#!{sys.executable}\n"),
    ):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return FakeCrontab(bin_dir)
