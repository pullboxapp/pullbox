"""Coverage data from every group must be readable and map to the checkout."""

import sys
from pathlib import Path

import pytest
from coverage import CoverageData
from defusedxml.ElementTree import parse

from scripts.combine_python_group_coverage import combine_reports, main
from scripts.python_test_groups import GROUPS

SOURCE = "src/pullbox/coverage_example.py"


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    source = tmp_path / SOURCE
    source.parent.mkdir(parents=True)
    source.write_text("a = 1\nb = 2\nc = 3\nd = 4\n", encoding="utf-8")
    reports = tmp_path / "test-results" / "py313"
    for group in GROUPS:
        (reports / group).mkdir(parents=True)
    return reports


def _coverage_file(reports: Path, group: str) -> Path:
    return reports / group / "coverage-data"


def _write_group(
    reports: Path,
    group: str,
    *,
    path: str = SOURCE,
    line: int = 1,
    branch: bool = False,
    touched_only: bool = False,
) -> None:
    data = CoverageData(basename=_coverage_file(reports, group))
    if branch:
        data.add_arcs({path: [(-1, line), (line, -1)]})
    else:
        data.add_lines({path: [] if touched_only else [line]})
    data.write()


def test_reports_union_from_absolute_and_relative_checkout_roots(
    reports: Path, tmp_path: Path
) -> None:
    paths = (
        f"/opt/actions/runner-a/_work/pullbox/pullbox/{SOURCE}",
        SOURCE,
        f"/opt/actions/runner-b/_work/pullbox/pullbox/{SOURCE}",
        SOURCE,
    )
    for line, (group, path) in enumerate(zip(GROUPS, paths, strict=True), start=1):
        _write_group(reports, group, path=path, line=line)
    originals = {group: _coverage_file(reports, group).read_bytes() for group in GROUPS}

    combined = combine_reports(reports)

    assert combined.get_data().measured_files() == {SOURCE}
    assert combined.get_data().lines(SOURCE) == [1, 2, 3, 4]
    assert not combined.get_data().has_arcs()
    xml = tmp_path / "coverage.xml"
    combined.xml_report(outfile=str(xml))
    root = parse(xml).getroot()
    assert root is not None
    assert [(line.attrib["number"], line.attrib["hits"]) for line in root.findall(".//line")] == [
        (str(number), "1") for number in range(1, 5)
    ]
    assert {group: _coverage_file(reports, group).read_bytes() for group in GROUPS} == originals


def test_combines_consistent_branch_data(reports: Path) -> None:
    for line, group in enumerate(GROUPS, start=1):
        _write_group(reports, group, line=line, branch=True)

    data = combine_reports(reports).get_data()

    assert data.has_arcs()
    assert set(data.arcs(SOURCE) or ()) == {
        arc for line in range(1, 5) for arc in ((-1, line), (line, -1))
    }


@pytest.mark.parametrize("damage", ["missing", "empty", "corrupt", "touched-only", "branch"])
def test_invalid_group_cannot_be_silently_dropped(reports: Path, damage: str) -> None:
    bad_group = GROUPS[-1]
    for group in GROUPS[:-1]:
        _write_group(reports, group)
    if damage == "empty":
        _coverage_file(reports, bad_group).touch()
    elif damage == "corrupt":
        _coverage_file(reports, bad_group).write_bytes(b"not SQLite")
    elif damage in {"touched-only", "branch"}:
        _write_group(
            reports,
            bad_group,
            touched_only=damage == "touched-only",
            branch=damage == "branch",
        )

    with pytest.raises(ValueError, match=bad_group):
        combine_reports(reports)


@pytest.mark.parametrize(
    "path",
    [
        "tests/coverage_example.py",
        "/runner/site-packages/pullbox/coverage_example.py",
        "/runner/src/pullbox/../pullbox/coverage_example.py",
        "/runner/src/pullbox/missing.py",
    ],
)
def test_coverage_path_must_resolve_to_current_pullbox_source(reports: Path, path: str) -> None:
    bad_group = GROUPS[-1]
    for group in GROUPS[:-1]:
        _write_group(reports, group)
    _write_group(reports, bad_group, path=path)

    with pytest.raises(ValueError, match=bad_group):
        combine_reports(reports)


def test_cli_reports_partial_coverage_without_a_new_threshold(
    reports: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for group in GROUPS:
        _write_group(reports, group)
    monkeypatch.setattr(sys, "argv", ["combine_python_group_coverage", "--reports", str(reports)])

    main()

    output = capsys.readouterr().out
    assert "Missing" in output and "25%" in output
    root = parse(Path("coverage.xml")).getroot()
    assert root is not None and root.attrib["line-rate"] == "0.25"


def test_cli_rejects_aggregate_below_production_threshold(
    reports: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for group in GROUPS:
        _write_group(reports, group)
    monkeypatch.setattr(
        sys,
        "argv",
        ["combine_python_group_coverage", "--reports", str(reports), "--fail-under", "90"],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert parse(Path("coverage.xml")).getroot().attrib["line-rate"] == "0.25"
