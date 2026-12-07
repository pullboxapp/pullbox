"""Combine coverage from every required group on one Python version."""

import argparse
from pathlib import Path, PurePosixPath

from coverage import Coverage, CoverageData
from coverage.exceptions import CoverageException
from coverage.results import should_fail_under

from scripts.python_test_groups import GROUPS

CONFIG = Path(__file__).resolve().parents[1] / ".github" / "python-groups-coveragerc"
SOURCE = PurePosixPath("src/pullbox")


def _local_filename(filename: str) -> str:
    if any(char in filename for char in ("\0", "\\")):
        raise ValueError("Invalid file path in coverage data")
    path = PurePosixPath(filename)
    if ".." in path.parts:
        raise ValueError("Invalid file path in coverage data")
    if path.is_absolute():
        # Runner checkouts have different absolute prefixes. Keep the actual
        # package-relative path rather than merging by basename.
        roots = [i for i in range(len(path.parts)) if path.parts[i : i + 2] == SOURCE.parts]
        if len(roots) != 1:
            raise ValueError("Coverage data did not refer to a Pullbox source file")
        path = PurePosixPath(*path.parts[roots[0] :])
    if not path.is_relative_to(SOURCE):
        raise ValueError("Coverage data did not refer to a Pullbox source file")
    local = Path(path)
    if not local.is_file() or not local.resolve().is_relative_to(Path(SOURCE).resolve()):
        raise ValueError("Coverage source file is missing from this checkout")
    return path.as_posix()


def _read_group(path: Path) -> tuple[CoverageData, dict[str, str]]:
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError("Missing or empty coverage-data")
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("Coverage data must be a standalone database")
    data = CoverageData(basename=path)
    data.read()
    filenames = {filename: _local_filename(filename) for filename in data.measured_files()}
    if not any(line > 0 for filename in filenames for line in data.lines(filename) or ()):
        raise ValueError("Coverage data contains no measured Pullbox lines")
    return data, filenames


def combine_reports(reports: Path) -> Coverage:
    """Return a reporter populated with the four groups' coverage data."""
    artifacts: list[tuple[str, CoverageData, dict[str, str]]] = []
    branch_mode = None
    for group in GROUPS:
        try:
            data, filenames = _read_group(reports / group / "coverage-data")
            if branch_mode is not None and data.has_arcs() != branch_mode:
                raise ValueError("Coverage groups use different branch modes")
            branch_mode = data.has_arcs()
            artifacts.append((group, data, filenames))
        except (CoverageException, OSError, ValueError) as exc:
            raise ValueError(f"{group}: {exc}") from exc

    reporter = Coverage(data_file=None, config_file=CONFIG)
    combined = reporter.get_data()
    for group, data, filenames in artifacts:
        try:
            combined.update(data, map_path=filenames.__getitem__)
        except CoverageException as exc:
            raise ValueError(f"{group}: {exc}") from exc
    return reporter


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--fail-under", type=int, default=0)
    args = parser.parse_args()
    if not 0 <= args.fail_under <= 100:
        parser.error("--fail-under must be a percentage from 0 to 100")
    try:
        reporter = combine_reports(args.reports)
        total = reporter.report(show_missing=True)
        reporter.xml_report(outfile="coverage.xml")
        if should_fail_under(total, args.fail_under, reporter.get_option("report:precision")):
            parser.error(f"Combined coverage {total:.2f}% is below {args.fail_under}%")
    except (CoverageException, OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
