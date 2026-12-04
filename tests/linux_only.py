"""Tests that cannot run on macOS because they exercise a Linux-only feature (or one open issue).

conftest skips each named test off Linux with its reason; nothing is skipped silently. Keys are
node ids without the parameter part.
"""

from __future__ import annotations

from typing import Final

_O_PATH = (
    "uses O_PATH and /proc/self/fd: the ro_binds descriptor logic exists only on Linux "
    "(open_ro_binds refuses elsewhere)"
)
_BWRAP = (
    "the bwrap sandbox exists only on Linux: sandbox.probe() is 'unsupported' on macOS, "
    "so the fake bwrap is never run"
)
_SUPERVISOR = "issue #156: the macOS supervisor neither ends nor reports leftover descendants"

MACOS_SUPERVISOR_156: Final = (
    "tests/test_codeexec.py::test_a_timeout_ends_a_sigterm_ignoring_setsid_grandchild",
    "tests/test_codeexec.py::test_descendants_that_cannot_be_ended_are_reported_not_hidden",
    "tests/test_codeexec.py::test_a_process_left_behind_by_a_normal_exit_is_ended",
    "tests/test_codeexec.py::test_a_killed_supervisor_takes_the_command_with_it_and_is_reported_lost",
    "tests/test_codeexec.py::test_a_killed_runner_takes_the_supervisor_and_the_command_with_it",
)

NEEDS_THE_BWRAP_SANDBOX: Final = (
    "tests/test_codeexec.py::test_a_sandboxed_run_wraps_the_command_and_reports_the_exit",
    "tests/test_codeexec.py::test_a_bwrap_that_fails_before_the_command_is_sandbox_failed",
    "tests/test_codeexec.py::test_a_sandboxed_timeout_ends_the_outer_process_and_its_child",
    "tests/test_codeexec.py::test_a_sandbox_that_ignores_sigterm_is_killed_after_the_grace",
    "tests/test_codeexec.py::test_a_signal_while_sandboxed_sends_sigterm_then_sigkill_after_the_grace",
    "tests/test_codeexec.py::test_the_sandboxed_argv_is_refused_when_it_does_not_end_with_the_command",
    "tests/test_codeexec.py::test_the_sandboxed_argv_is_refused_without_a_passed_seccomp_filter",
    "tests/test_codeexec.py::test_the_wrapper_passes_the_argv_verbatim_after_the_double_dash",
    "tests/test_codeexec.py::test_a_bwrap_error_after_the_child_pid_is_sandbox_failed",
    "tests/test_codeexec.py::test_a_stopped_run_with_only_the_child_pid_counts_as_started",
    "tests/test_codeexec.py::test_a_sandboxed_run_with_an_exit_code_line_is_a_result_even_if_it_prints_bwrap",
    "tests/test_codeexec.py::test_a_command_that_exits_1_with_its_own_output_is_a_result",
    "tests/test_coderun.py::test_a_configured_run_creates_skips_and_removes_the_throwaway",
    "tests/test_coderun.py::test_the_phase_and_the_audit_record_of_the_code_run",
    "tests/test_coderun.py::test_the_runner_sees_a_verified_throwaway_and_it_is_removed_after",
    "tests/test_coderun.py::test_a_runner_that_raises_still_gets_its_throwaway_removed",
    "tests/test_coderun.py::test_a_signal_during_the_runner_removes_the_throwaway_and_cancels",
    "tests/test_coderun.py::test_a_runner_skip_reaches_the_file_the_audit_record_and_the_prompt",
    "tests/test_coderun.py::test_the_runner_gets_a_profile_the_fake_grammar_accepts",
    "tests/test_coderun.py::test_a_usable_sandbox_runs_the_command_through_the_default_runner",
    "tests/test_coderun.py::test_an_unusable_sandbox_skips_and_never_calls_the_runner",
    "tests/test_coderun.py::test_a_missing_bwrap_skips_as_unavailable",
    "tests/test_coderun.py::test_off_never_probes_and_a_usable_preferred_is_sandboxed",
    "tests/test_coderun.py::test_a_refused_ro_bind_skips_and_the_throwaway_is_removed",
    "tests/test_coderun.py::test_descriptors_are_closed_after_the_runner_even_when_it_raises",
    "tests/test_crash_run.py::test_a_runner_killed_in_the_code_run_phase_ends_runner_lost_and_the_throwaway_is_removed",
    "tests/test_crash_run.py::test_a_throwaway_that_cannot_be_removed_after_the_kill_is_recorded_as_leaked",
    "tests/test_dryrun.py::test_wtctl_is_listed_when_a_code_run_is_configured_and_it_is_present",
    "tests/test_dryrun.py::test_a_usable_bwrap_gives_an_ok_probe_no_skip_and_a_bwrap_tool",
    "tests/test_dryrun.py::test_an_unusable_bwrap_would_skip_a_required_run_with_sandbox_unavailable",
    "tests/test_dryrun.py::test_no_bwrap_at_all_is_unavailable_with_a_null_tool",
    "tests/test_dryrun.py::test_preferred_with_no_sandbox_would_not_skip",
    "tests/test_dryrun.py::test_ro_binds_are_checked_as_a_real_run_does_and_closed_at_once",
    "tests/test_dryrun.py::test_a_preferred_sandbox_with_a_refused_ro_bind_would_skip_ro_bind_refused",
    "tests/test_dryrun.py::test_the_dry_run_knows_a_missing_wtctl_and_a_full_leak_cap",
    "tests/test_dryrun.py::test_four_leaks_and_wtctl_present_would_not_skip",
    "tests/test_dryrun.py::test_an_unreadable_store_gives_no_leak_reason",
    "tests/test_dryrun.py::test_an_overlong_bwrap_version_is_unavailable_and_the_plan_validates",
    "tests/test_dryrun.py::test_the_leak_count_creates_no_wal_side_files_on_a_closed_store",
    "tests/test_dryrun.py::test_the_prompt_of_a_configured_repo_names_the_skip_a_real_run_would_report",
    "tests/test_dryrun.py::test_the_prompt_of_a_configured_repo_without_a_skip_says_not_run_in_a_dry_run",
)

NEEDS_O_PATH_AND_PROC_FD: Final = (
    "tests/test_sandbox.py::test_the_argv_is_accepted_by_the_fake_grammar_with_open_descriptors",
    "tests/test_sandbox.py::test_an_ro_bind_is_opened_validated_and_bound_by_descriptor",
    "tests/test_sandbox.py::test_a_directory_swapped_for_a_symlink_after_the_check_still_binds_the_original",
    "tests/test_sandbox.py::test_system_and_unusable_entries_are_refused",
    "tests/test_sandbox.py::test_locations_holding_host_sockets_or_the_wsl_store_are_refused_by_equal_contains_inside",
    "tests/test_sandbox.py::test_an_entry_equal_to_containing_or_inside_the_throwaway_is_refused",
    "tests/test_sandbox.py::test_the_home_directory_and_credential_components_are_refused",
    "tests/test_sandbox.py::test_a_file_is_refused_and_one_bad_entry_closes_the_good_ones",
    "tests/test_sandbox.py::test_duplicates_are_bound_once_and_the_count_is_bounded",
    "tests/test_sandbox.py::test_prepare_builds_the_plan_and_closes_descriptors",
    "tests/test_sandbox.py::test_prepare_skips_for_a_refused_bind_and_closes_everything",
    "tests/test_sandbox.py::test_prepare_runs_nothing_when_the_filter_cannot_be_made",
)

LINUX_ONLY: Final[dict[str, str]] = {
    **dict.fromkeys(NEEDS_O_PATH_AND_PROC_FD, _O_PATH),
    **dict.fromkeys(NEEDS_THE_BWRAP_SANDBOX, _BWRAP),
    **dict.fromkeys(MACOS_SUPERVISOR_156, _SUPERVISOR),
}
