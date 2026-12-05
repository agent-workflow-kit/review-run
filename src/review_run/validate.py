"""``review-run validate``: an offline, read-only check that the config loads and the environment
can run a review (interface.md, ``validate``; issue #55).

Checks, in order; the first failure ends the command with its error envelope:

1. the config (every file, every ``repos.<id>`` entry): ``config_invalid``, exit 2;
2. the sibling tools: ``tool_missing`` or ``tool_too_old`` (exit 12) through the gateway's
   ``--version`` calls, the same check as ``run`` step 1 (b);
3. the state root: ``state_unsafe`` (exit 12). Nothing is created;
4. the plugin trees (the bundled plugin and every configured ``plugin_dirs`` entry): the run-time
   walk, so a refused entry is ``config_invalid``;
5. the skill of the config and of each repo entry, resolved as ``run`` does: ``skill_not_found``,
   exit 2;
6. ``wtctl`` when a repo configures a code run: present but failing ``--version`` is
   ``lower_failed`` (exit 12).

What is not a failure is a closed warning code: ``wtctl_missing`` (the code run would be skipped),
``sandbox_unavailable`` and ``sandbox_unsupported`` (a ``required`` code run would be skipped, and
a ``preferred`` one too when bwrap works but the seccomp filter cannot be made or loaded; on
macOS ``required`` always warns ``sandbox_unsupported``, since Seatbelt is weaker than bwrap and
only ``preferred`` uses it),
``sandbox_lowered`` (a ``preferred`` code run would run unsandboxed: no usable bwrap, or on macOS
no usable Seatbelt),
``tool_version_unknown``.

The only processes are the ``--version`` calls and, when a code run is configured with a sandbox
other than ``off``, the sandbox availability probe, all through the gateway. The output carries
counts, closed words and parsed versions only: never a path or any text from the host.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from . import installrun, preflight, sandbox
from . import settings as run_settings
from .config import Config, load_config
from .errors import ReviewRunError, printable
from .store import default_state_root

SCHEMA_VERSION: Final = 1
WARNINGS: Final = (
    "sandbox_lowered",
    "sandbox_unavailable",
    "sandbox_unsupported",
    "tool_version_unknown",
    "wtctl_missing",
)


def _dotted(version: tuple[int, int, int] | None) -> str | None:
    return None if version is None else ".".join(map(str, version))


def _repo_ids(config: Config) -> list[str]:
    repos = config.file.get("repos", {})
    return [key for key in sorted(repos) if isinstance(repos[key], dict)]


def _repo_entries(config: Config) -> list[dict[str, Any]]:
    repos = config.file.get("repos", {})
    return [repos[key] for key in _repo_ids(config)]


def _plugin_dirs(config: Config) -> list[str]:
    found = list(config.resolve(None).values["plugin_dirs"])
    for entry in _repo_entries(config):
        found.extend(entry.get("plugin_dirs") or [])
    return sorted(set(found), key=os.fsencode)


def _sandbox_modes(config: Config) -> list[str]:
    """The ``run_pr_code.sandbox`` of every repo entry that configures a code run."""
    modes: set[str] = set()
    for repo in _repo_ids(config):
        code = config.resolve(repo).values["run_pr_code"]  # the schema defaults are merged in
        if isinstance(code, dict):
            modes.add(str(code["sandbox"]))
    return sorted(modes)


def _install_needs_python(config: Config) -> bool:
    """Whether any repo's install phase has allowed hosts (the forwarder then needs python3)."""
    for repo in _repo_ids(config):
        code = config.resolve(repo).values["run_pr_code"]
        if (
            isinstance(code, dict)
            and code.get("install_command")
            and code.get("install_allow_hosts")
        ):
            return True
    return False


def _check_skills(config: Config) -> None:
    """The skill of the global config and of each repo entry resolves as in ``run``
    (``skill_not_found``, exit 2) over the bundled plugin and the effective ``plugin_dirs``."""
    for repo in (None, *_repo_ids(config)):
        values = config.resolve(repo).values
        preflight.resolve_skill(str(values["skill"]), values["plugin_dirs"])


def _check_plugins(config: Config) -> int:
    """The run-time checks of every plugin tree, one by one. Returns how many were checked."""
    bundled = os.path.realpath(run_settings.bundled_plugin_dir())
    trees = [bundled, *(d for d in _plugin_dirs(config) if os.path.realpath(d) != bundled)]
    for tree in trees:
        preflight.check_placeholders([tree])
        preflight.hash_plugin_dirs([tree])
    return len(trees)


def _wtctl(modes: list[str]) -> bool:
    """Whether ``wtctl`` is missing while a code run is configured (``tool_missing`` only; a
    wtctl that is present but fails is a failure, as in ``plan_run``)."""
    if not modes:
        return False
    try:
        preflight.tool_version("wtctl")
    except ReviewRunError as exc:
        if exc.reason != "tool_missing":
            raise
        return True
    return False


@dataclass(frozen=True)
class ValidateResult:
    config_files: int
    repos: int
    tools: tuple[tuple[str, str | None, str | None], ...]  # name, version, minimum
    state_root: str  # ``ok`` or ``absent``
    plugins: int
    code_run: bool
    sandbox_probe: str  # ``ok``, ``unavailable``, ``unsupported`` or ``not_applicable``
    warnings: tuple[str, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "config": {"files": self.config_files, "repos": self.repos},
            "tools": [
                {"name": name, "version": version, "minimum": minimum}
                for name, version, minimum in self.tools
            ],
            "state_root": self.state_root,
            "plugins": self.plugins,
            "code_run": self.code_run,
            "sandbox_probe": self.sandbox_probe,
            "warnings": list(self.warnings),
        }

    def human(self) -> str:
        lines = [
            f"config: ok ({self.config_files} file(s), {self.repos} repo entr(ies))",
            *(
                f"tool {name}: {printable(version or 'version unknown')}"
                for name, version, _minimum in self.tools
            ),
            f"state root: {self.state_root}",
            f"plugin trees: {self.plugins} ok",
            f"code run: {'configured' if self.code_run else 'not configured'}, "
            f"sandbox probe {self.sandbox_probe}",
        ]
        lines += [f"warning: {printable(code)}" for code in self.warnings]
        lines.append("ok" if not self.warnings else "ok, with warnings")
        return "\n".join(lines) + "\n"


def validate(
    config_path: Path | None = None, env: Mapping[str, str] | None = None
) -> ValidateResult:
    """Run the checks. Raises ``ReviewRunError`` (see the module text) on the first failure."""
    config = load_config(config_path, env)
    versions = preflight.check_tools()
    root = default_state_root(env)
    preflight.check_state_root(root)
    plugins = _check_plugins(config)
    _check_skills(config)
    modes = _sandbox_modes(config)
    warnings: set[str] = set()
    if any(version is None for version in versions.values()):
        warnings.add("tool_version_unknown")
    if _wtctl(modes):
        warnings.add("wtctl_missing")
    probe_state = "not_applicable"
    # `off` never probes, and `required` on macOS always skips (D-52), whatever a probe says
    if any(
        mode == "preferred" or (mode != "off" and not sandbox.required_unsupported())
        for mode in modes
    ):
        found = sandbox.probe()
        probe_state = found.state
        if probe_state != "ok":
            skip_reason = (
                "sandbox_unsupported" if probe_state == "unsupported" else "sandbox_unavailable"
            )
            filter_missing = found.filter_missing
            if "required" in modes and not sandbox.required_unsupported():
                warnings.add(skip_reason)
            if "preferred" in modes:
                warnings.add(skip_reason if filter_missing else "sandbox_lowered")
    if "required" in modes and sandbox.required_unsupported():
        warnings.add("sandbox_unsupported")  # macOS: Seatbelt is weaker; `required` skips (D-52)
    if _install_needs_python(config) and installrun.host_python() is None:
        warnings.add("sandbox_unavailable")  # the install phase's forwarder needs a host python3
    tools = tuple(
        (name, _dotted(versions[name]), _dotted(preflight.MIN_VERSIONS.get(name)))
        for name in sorted(versions)
    )
    return ValidateResult(
        config_files=len(config.files),
        repos=len(_repo_entries(config)),
        tools=tools,
        state_root="absent" if not os.path.lexists(root) else "ok",
        plugins=plugins,
        code_run=bool(modes),
        sandbox_probe=probe_state,
        warnings=tuple(sorted(warnings)),
    )


__all__ = ["WARNINGS", "ValidateResult", "validate"]
