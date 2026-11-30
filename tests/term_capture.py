"""A minimal terminal emulator for the pty test of ``review-run tui``: it keeps the screen text
that ncurses draws for ``TERM=xterm`` (cursor addressing, erase, insert and delete, repeat) and
ignores everything that only changes attributes or modes. Not a general emulator."""

from __future__ import annotations

import codecs
import re

_CSI = re.compile(r"\x1b\[([?>]?)([0-9;]*)([ -/]*)([@-~])")
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ESC2 = re.compile(r"\x1b[()*+][0-9A-Za-z]|\x1b[=>78cDEHMNO]")


def _width(ch: str) -> int:
    import unicodedata

    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class Screen:
    def __init__(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols
        self.grid = [[" "] * cols for _ in range(rows)]
        self.y = self.x = 0
        self._last = " "
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending = ""
        self.raw = b""

    # -- output -----------------------------------------------------------------------------

    def lines(self) -> list[str]:
        return ["".join(row).rstrip() for row in self.grid]

    def text(self) -> str:
        return "\n".join(self.lines())

    # -- input ------------------------------------------------------------------------------

    def feed(self, data: bytes) -> None:
        self.raw += data
        self._pending += self._decoder.decode(data)
        s = self._pending
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == "\x1b":
                m = _CSI.match(s, i) or _OSC.match(s, i) or _ESC2.match(s, i)
                if m is None:
                    if len(s) - i < 64 and not s.endswith("\x1b", i):
                        break  # an incomplete sequence: wait for more bytes
                    if len(s) - i < 64:
                        break
                    i += 1
                    continue
                if m.re is _CSI:
                    self._csi(m.group(1), m.group(2), m.group(4))
                i = m.end()
                continue
            i += 1
            if ch == "\r":
                self.x = 0
            elif ch == "\n":
                self.y = min(self.y + 1, self.rows - 1)
            elif ch == "\b":
                self.x = max(self.x - 1, 0)
            elif ch == "\t":
                self.x = min((self.x // 8 + 1) * 8, self.cols - 1)
            elif ch < " " or ch == "\x7f":
                continue
            else:
                self._put(ch)
        self._pending = s[i:]

    def _put(self, ch: str) -> None:
        w = _width(ch)
        if w == 0:
            return
        if self.x + w > self.cols:
            self.x, self.y = 0, min(self.y + 1, self.rows - 1)
        self.grid[self.y][self.x] = ch
        if w == 2 and self.x + 1 < self.cols:
            self.grid[self.y][self.x + 1] = ""
        self.x = min(self.x + w, self.cols - 1)
        self._last = ch

    def _csi(self, priv: str, params: str, final: str) -> None:
        nums = [int(p) if p else 0 for p in params.split(";")] if params else []
        n = nums[0] if nums and nums[0] else 1
        if priv:
            return
        if final in "Hf":
            row = nums[0] if nums and nums[0] else 1
            col = nums[1] if len(nums) > 1 and nums[1] else 1
            self.y, self.x = min(row - 1, self.rows - 1), min(col - 1, self.cols - 1)
        elif final == "A":
            self.y = max(self.y - n, 0)
        elif final == "B":
            self.y = min(self.y + n, self.rows - 1)
        elif final == "C":
            self.x = min(self.x + n, self.cols - 1)
        elif final == "D":
            self.x = max(self.x - n, 0)
        elif final == "G":
            self.x = min(n - 1, self.cols - 1)
        elif final == "d":
            self.y = min(n - 1, self.rows - 1)
        elif final == "J":
            mode = nums[0] if nums else 0
            if mode == 2 or mode == 3:
                self.grid = [[" "] * self.cols for _ in range(self.rows)]
            elif mode == 0:
                self._erase(self.y, self.x, self.cols)
                for r in range(self.y + 1, self.rows):
                    self._erase(r, 0, self.cols)
            elif mode == 1:
                for r in range(self.y):
                    self._erase(r, 0, self.cols)
                self._erase(self.y, 0, self.x + 1)
        elif final == "K":
            mode = nums[0] if nums else 0
            if mode == 0:
                self._erase(self.y, self.x, self.cols)
            elif mode == 1:
                self._erase(self.y, 0, self.x + 1)
            else:
                self._erase(self.y, 0, self.cols)
        elif final == "X":
            self._erase(self.y, self.x, min(self.x + n, self.cols))
        elif final == "P":
            row = self.grid[self.y]
            del row[self.x : self.x + n]
            row.extend([" "] * (self.cols - len(row)))
        elif final == "@":
            row = self.grid[self.y]
            row[self.x : self.x] = [" "] * n
            del row[self.cols :]
        elif final == "b":
            for _ in range(n):
                self._put(self._last)
        elif final == "L":
            for _ in range(n):
                self.grid.insert(self.y, [" "] * self.cols)
                self.grid.pop()
        elif final == "M":
            for _ in range(n):
                del self.grid[self.y]
                self.grid.append([" "] * self.cols)
        # m (attributes), h/l (modes), r (scroll region), t, c, n and the like: ignored

    def _erase(self, row: int, start: int, stop: int) -> None:
        for c in range(start, min(stop, self.cols)):
            self.grid[row][c] = " "
