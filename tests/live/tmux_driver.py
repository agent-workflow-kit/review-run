"""A headless terminal for the live suites: a private tmux server driven with ``send-keys`` and
``capture-pane`` (issues #42, #49 and #39).

Isolation: every tmux call names its own socket (``-L <name>``) under a private ``TMUX_TMPDIR``, uses
``-f /dev/null`` (no user configuration) and gets only the HOME and XDG variables of the test. The
server is ended with ``kill-server`` on that same private socket, never by name or pattern, and
the socket directory is under the test's temporary directory. Nothing here touches the user's own
tmux server.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path


def tmux_path() -> str | None:
    return shutil.which("tmux")


class Tmux:
    """One private tmux server with at most a few sessions."""

    def __init__(self, root: Path, env: dict[str, str]) -> None:
        self.root = root
        self.tmpdir = root / "tmux"
        self.tmpdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.socket = f"rrlive-{uuid.uuid4().hex[:10]}"
        # no LD_LIBRARY_PATH: a Homebrew tmux must not load the system libc
        self.env = {k: v for k, v in env.items() if k != "LD_LIBRARY_PATH"}
        self.env["TMUX_TMPDIR"] = str(self.tmpdir)
        self.env.pop("TMUX", None)
        self.started = False

    def tmux(self, *args: str, check: bool = True) -> str:
        proc = subprocess.run(  # noqa: S603
            [str(tmux_path()), "-L", self.socket, "-f", "/dev/null", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"tmux {args[0]} failed ({proc.returncode}): {proc.stderr}")
        return proc.stdout

    def version(self) -> str:
        return subprocess.run(  # noqa: S603
            [str(tmux_path()), "-V"], env=self.env, capture_output=True, text=True, check=True
        ).stdout.strip()

    def start(self, command: str, *, cols: int = 100, rows: int = 30, name: str = "s") -> None:
        """A detached session running ``sh -c <command>`` (the command string is trusted test
        text)."""
        self.tmux(
            "new-session", "-d", "-s", name, "-x", str(cols), "-y", str(rows), "sh", "-c", command
        )
        self.started = True

    def capture(self, name: str = "s") -> str:
        return self.tmux("capture-pane", "-p", "-t", name)

    def lines(self, name: str = "s") -> list[str]:
        return self.capture(name).split("\n")

    def send(self, *keys: str, name: str = "s") -> None:
        self.tmux("send-keys", "-t", name, *keys)

    def send_literal(self, text: str, name: str = "s") -> None:
        self.tmux("send-keys", "-t", name, "-l", text)

    def format(self, fmt: str, name: str = "s") -> str:
        return self.tmux("display-message", "-p", "-t", name, fmt).strip()

    def resize(self, cols: int, rows: int, name: str = "s") -> None:
        self.tmux("resize-window", "-t", name, "-x", str(cols), "-y", str(rows))

    def wait_for(self, text: str, seconds: float = 15.0, name: str = "s") -> str:
        return self.wait_until(lambda screen: text in screen, seconds, name, f"{text!r}")

    def wait_until(
        self,
        check: Callable[[str], bool],
        seconds: float = 15.0,
        name: str = "s",
        what: str = "the condition",
    ) -> str:
        end = time.monotonic() + seconds
        screen = ""
        while time.monotonic() < end:
            screen = self.capture(name)
            if check(screen):
                return screen
            time.sleep(0.1)
        raise AssertionError(f"{what} never held; screen:\n{screen}")

    def alive(self, name: str = "s") -> bool:
        return (
            subprocess.run(  # noqa: S603
                [str(tmux_path()), "-L", self.socket, "-f", "/dev/null", "has-session", "-t", name],
                env=self.env,
                capture_output=True,
                check=False,
                timeout=30,
            ).returncode
            == 0
        )

    def close(self) -> None:
        """End the private server (and every process in it) through its own socket."""
        if self.started:
            subprocess.run(  # noqa: S603
                [str(tmux_path()), "-L", self.socket, "-f", "/dev/null", "kill-server"],
                env=self.env,
                capture_output=True,
                check=False,
                timeout=30,
            )
            self.started = False
        sock = self.tmpdir / f"tmux-{os.getuid()}" / self.socket
        assert not sock.exists() or not self.alive_socket(), "the private tmux server is still up"

    def alive_socket(self) -> bool:
        return self.tmux("list-sessions", check=False) != ""
