"""Aggregate Python report inputs must be complete, disjoint and successful."""

import sys
from pathlib import Path

import pytest
from defusedxml.ElementTree import parse

from scripts.merge_python_group_junit import main, merge_reports

GROUPS = (
    "release-contracts",
    "database-lifecycle",
    "metadata-identity-integration",
    "remaining-python",
)


def _junit(cases: str, *, tests: int = 1, skipped: int = 0, time: str = "2.500") -> str:
    return (
        '<testsuites name="pytest tests"><testsuite name="pytest" errors="0" failures="0"'
        f' skipped="{skipped}" tests="{tests}" time="{time}">'
        f"{cases}</testsuite></testsuites>"
    )


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    for group in GROUPS:
        directory = tmp_path / group
        directory.mkdir()
        case = f'<testcase classname="tests.test_{group}" name="test_case" time="1.25" />'
        (directory / "test-results.xml").write_text(_junit(case), encoding="utf-8")
    return tmp_path


def test_merges_reports_with_original_case_payload_and_labeled_duration(reports: Path) -> None:
    (reports / "release-contracts" / "test-results.xml").write_text(
        _junit(
            '<testcase classname="tests.test_release" name="test_skip[param]" time="4.250">'
            '<skipped message="not configured" /><system-out>preserved &amp; escaped</system-out>'
            "</testcase>",
            skipped=1,
            time="7.125",
        ),
        encoding="utf-8",
    )
    root = merge_reports(reports)
    assert root.tag == "testsuites"
    [suite] = root.findall("testsuite")
    assert suite.attrib == {
        "name": "pytest",
        "tests": "4",
        "errors": "0",
        "failures": "0",
        "skipped": "1",
        "time": "14.625",
    }
    assert len(suite.findall("testcase")) == 4
    properties = {p.attrib["name"]: p.attrib["value"] for p in suite.findall("properties/property")}
    assert properties == {
        "duration_semantics": "sum-of-group-pytest-elapsed-seconds",
        "group.release-contracts.pytest_elapsed_seconds": "7.125",
        "group.database-lifecycle.pytest_elapsed_seconds": "2.500",
        "group.metadata-identity-integration.pytest_elapsed_seconds": "2.500",
        "group.remaining-python.pytest_elapsed_seconds": "2.500",
    }
    [case] = suite.findall("testcase[@classname='tests.test_release']")
    assert case.attrib["name"] == "test_skip[param]"
    assert case.attrib["time"] == "4.250"
    skip = case.find("skipped")
    assert skip is not None and skip.attrib["message"] == "not configured"
    assert case.findtext("system-out") == "preserved & escaped"


def test_requires_every_group(reports: Path) -> None:
    (reports / "database-lifecycle" / "test-results.xml").unlink()
    with pytest.raises(ValueError, match="database-lifecycle"):
        merge_reports(reports)


@pytest.mark.parametrize(
    "report",
    [
        "<testsuites><testsuite/>",
        "<!DOCTYPE testsuites><testsuites/>",
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"/>', tests=2),
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"/>', skipped=1),
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"/>', time="NaN"),
        _junit('<testcase classname="tests.test_db" name="test_a" time="-1"/>'),
        _junit('<testcase classname="tests.test_db" time="1"/>'),
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"><failure/></testcase>'),
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"><error/></testcase>'),
        _junit('<testcase classname="tests.test_db" name="test_a" time="1"/>').replace(
            'errors="0"', 'errors="1"'
        ),
        _junit("", tests=0),
    ],
)
def test_rejects_invalid_or_failed_junit(reports: Path, report: str) -> None:
    (reports / "database-lifecycle" / "test-results.xml").write_text(report, encoding="utf-8")
    with pytest.raises(ValueError, match="database-lifecycle"):
        merge_reports(reports)


def test_rejects_case_overlap_between_groups(reports: Path) -> None:
    (reports / "database-lifecycle" / "test-results.xml").write_text(
        (reports / "release-contracts" / "test-results.xml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate testcase"):
        merge_reports(reports)


@pytest.mark.parametrize("complete", [True, False])
def test_cli_writes_only_a_complete_aggregate(
    reports: Path, monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    output = reports / "merged.xml"
    monkeypatch.setattr(sys, "argv", ["merge", "--reports", str(reports), "--output", str(output)])
    if complete:
        main()
        assert parse(output).findall("testsuite/testcase")
    else:
        (reports / "remaining-python" / "test-results.xml").unlink()
        with pytest.raises(SystemExit) as error:
            main()
        assert error.value.code == 2
        assert not output.exists()
