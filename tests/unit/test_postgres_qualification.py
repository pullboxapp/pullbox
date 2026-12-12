"""The required lane must not turn pytest skips or deselection into green evidence."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_release_scale_opt_in_requires_both_large_browser_runs(monkeypatch):
    from scripts.run_postgres_qualification import required_nodes

    monkeypatch.delenv("PULLBOX_TEST_LARGE_CUTOVER", raising=False)
    regular = set(required_nodes())
    monkeypatch.setenv("PULLBOX_TEST_LARGE_CUTOVER", "1")
    prefix = (
        "tests/integration/test_postgres_source_handoff.py::"
        "test_recheck_original_source_and_reviewed_target"
    )
    assert set(required_nodes()) - regular == {f"{prefix}[{v}-large-browser]" for v in (16, 18)}


def test_gate_requires_mixed_folder_rollback_and_stale_conflict_recovery_on_both_majors():
    from scripts.run_postgres_qualification import required_nodes

    nodes = set(required_nodes())
    module = "tests/integration/test_postgres_mylar.py::"
    for major in (16, 18):
        for flag in (True, False):
            assert f"{module}test_review_series_title[{major}-{flag}]" in nodes
            assert f"{module}test_reference_series_title[{major}-{flag}]" in nodes
        for provider in ("metron", "gcd"):
            assert f"{module}test_conflict_followup[{major}-{provider}]" in nodes
            for in_place in (False, True):
                for layout in ("only", "mixed", "unmatched"):
                    assert (
                        f"{module}test_first_series[{major}-{layout}-{in_place}-{provider}]"
                        in nodes
                    )
                assert f"{module}test_mixed_folder[{major}-True-{in_place}-{provider}]" in nodes
                assert f"{module}test_recheck_at_placement[{major}-{in_place}-{provider}]" in nodes
                for state in ("unknown", "foreign_stale"):
                    assert (
                        f"{module}test_recorded_match[{major}-{state}-{in_place}-{provider}]"
                        in nodes
                    )


def test_gate_requires_current_and_legacy_rehearsals_on_both_majors():
    from scripts.run_postgres_qualification import required_nodes

    nodes = set(required_nodes())
    rehearsal = (
        "tests/integration/test_postgres_transfer_rehearsal.py::test_complete_verified_rehearsal"
    )
    release = (
        "tests/integration/test_migration_upgrade.py::test_populated_release_backup_to_postgresql"
    )
    for major in (16, 18):
        assert f"{rehearsal}[{major}]" not in nodes
        for legacy in (True, False):
            assert f"{rehearsal}[{major}-{legacy}]" in nodes
        for revision in ("n5h6i7j8k901", "p3d456789abc"):
            assert f"{release}[{major}-{revision}]" in nodes


def test_gate_requires_gcd_add_and_exact_follow_up_on_both_majors():
    from scripts.run_postgres_qualification import required_nodes

    nodes = set(required_nodes())
    module = "tests/integration/test_postgres_gcd_series.py::"
    for major in (16, 18):
        assert f"{module}test_gcd_add[{major}]" in nodes
        assert f"{module}test_exact_follow_up[{major}]" in nodes


def test_gate_requires_recovering_from_target_failures_and_cancellation():
    from scripts.run_postgres_qualification import required_nodes

    module = "tests/integration/test_postgres_transfer_stage.py::"
    for major in (16, 18):
        assert (
            f"{module}test_full_target_stays_closed_and_original_retries_on_new_target[{major}]"
            in required_nodes()
        )
        name = (
            "tests/integration/test_postgres_transfer_interruption.py::"
            "test_inflight_copy_is_never_activated"
        )
        for interruption in ("outage", "cancel"):
            assert f"{name}[{major}-{interruption}]" in required_nodes()


@pytest.mark.parametrize(
    ("selection", "skip", "success"),
    [("", False, True), ("", True, False), ("-k one", False, False)],
)
def test_requires_each_selected_case_to_actually_pass(tmp_path, selection, skip, success):
    (tmp_path / "test_trial.py").write_text(
        "import pytest\ndef test_one(): pass\ndef test_two(): "
        + ("pytest.skip('no database')" if skip else "pass")
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from scripts.run_postgres_qualification import run_required; "
            "raise SystemExit(run_required(['test_trial.py::test_one','test_trial.py::test_two']))",
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
            "PYTEST_ADDOPTS": selection,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    if not success:
        assert "Required PostgreSQL cases without a pass:\ntest_trial.py::test_two" in result.stderr
