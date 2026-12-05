"""The reuse pilot reports possibilities without authorizing a test skip."""

from pathlib import Path

import pytest
import yaml

from scripts import ci_reuse_shadow as shadow

ROOT = Path(__file__).resolve().parents[2]
RELEASE_TEST = "tests/unit/test_development_image_workflow.py"
APP_TEST = "tests/unit/test_reader_api.py"
WORKFLOW = ".github/workflows/docker-release.yml"


def test_group_projection_distinguishes_release_test_edits() -> None:
    previous = {RELEASE_TEST: b"before", APP_TEST: b"same", WORKFLOW: b"same"}
    current = previous | {RELEASE_TEST: b"after"}
    assert shadow.compare_trees(previous, current) == {
        "whole-job": "source-changed",
        "release-contracts": "source-changed",
        "remaining-python": "source-match-only",
    }


@pytest.mark.parametrize("path", [WORKFLOW, "tests/conftest.py", "pyproject.toml"])
def test_shared_and_release_workflow_inputs_are_not_excluded(path: str) -> None:
    assert set(shadow.compare_trees({path: b"old"}, {path: b"new"}).values()) == {"source-changed"}


def test_removed_or_added_test_invalidates_whole_and_remaining() -> None:
    assert set(shadow.compare_trees({}, {APP_TEST: b"new"}).values()) == {"source-changed"}
    assert set(shadow.compare_trees({APP_TEST: b"old"}, {}).values()) == {"source-changed"}


def test_no_baseline_cannot_show_a_match() -> None:
    assert set(shadow.compare_trees(None, {APP_TEST: b"new"}).values()) == {"baseline-unavailable"}


def test_junit_reports_worker_time_and_wall_time_without_claiming_savings(tmp_path: Path) -> None:
    report = tmp_path / "test-results.xml"
    report.write_text(
        '<testsuites><testsuite time="5.0" tests="3" errors="0" failures="0" skipped="1">'
        '<testcase classname="tests.unit.test_development_image_workflow" '
        'name="test_example[a]" time="3.0"/>'
        '<testcase classname="tests.unit.test_local_security_scan_contracts" '
        'name="test_example[b]" time="3.0"/>'
        '<testcase classname="tests.unit.test_reader_api" name="test_api" time="1.0"><skipped/>'
        "</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    elapsed, groups = shadow.read_timings(report)
    assert elapsed == 5.0
    assert groups == {
        "whole-job": {"cases": 3, "skipped": 1, "test_seconds": 7.0},
        "release-contracts": {"cases": 2, "skipped": 0, "test_seconds": 6.0},
        "remaining-python": {"cases": 1, "skipped": 1, "test_seconds": 1.0},
    }


@pytest.mark.parametrize(
    "case",
    [
        '<testcase classname="tests.unit.test_development_image_workflow" name="x" time="NaN"/>',
        '<testcase classname="tests.unit.test_development_image_workflow" name="x" time="1">'
        "<failure/></testcase>",
        '<testcase classname="tests.unit.test_reader_api" name="x" time="1"/>',
    ],
)
def test_incomplete_failed_or_invalid_junit_is_not_a_measurement(tmp_path: Path, case: str) -> None:
    report = tmp_path / "test-results.xml"
    report.write_text(
        '<testsuites><testsuite time="5.0" tests="3" errors="0" failures="0" skipped="0">'
        '<testcase classname="tests.unit.test_local_security_scan_contracts" name="y" time="1"/>'
        '<testcase classname="tests.unit.test_reader_api" name="z" time="1"/>'
        f"{case}</testsuite></testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        shadow.read_timings(report)


def test_measurement_follows_full_required_python_run() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    for job_name in ("test", "test-production"):
        steps = jobs[job_name]["steps"]
        run = next(step for step in steps if step.get("name") == "Run tests with coverage")
        measure = next(step for step in steps if step.get("name") == "Measure CI reuse candidates")
        assert "--ignore=tests/e2e" in run["run"]
        assert '-n "${PYTEST_WORKERS}"' in run["run"]
        assert "--cov-fail-under" in run["run"]
        assert "if" not in run
        assert "if" in measure and measure["if"] == "success()"
        assert steps.index(run) < steps.index(measure)
        assert "scripts.ci_reuse_shadow" in measure["run"]
        assert "test-results.xml" in measure["run"]
        assert not run.get("continue-on-error")
    assert jobs["test-production"]["strategy"]["matrix"]["include"][0]["coverage_fail_under"] == 90
