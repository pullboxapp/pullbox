"""Merge successful Python group reports for diagnostics."""

import argparse
import math
from pathlib import Path
from xml.etree.ElementTree import Element, ElementTree, ParseError, SubElement

from defusedxml.ElementTree import parse

GROUPS = (
    "release-contracts",
    "database-lifecycle",
    "metadata-identity-integration",
    "remaining-python",
)
DURATION_SEMANTICS = "sum-of-group-pytest-elapsed-seconds"


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("invalid duration in JUnit")
    return seconds


def _read_group(report: Path) -> tuple[list[Element], int, str]:
    if not report.is_file():
        raise ValueError("missing test-results.xml")
    root = parse(report, forbid_dtd=True).getroot()
    if root is None or root.tag != "testsuites" or len(root) != 1 or root[0].tag != "testsuite":
        raise ValueError("expected one pytest testsuite")
    suite = root[0]
    if any(
        child.tag not in {"testcase", "properties", "system-out", "system-err"} for child in suite
    ):
        raise ValueError("unexpected element in pytest testsuite")
    cases = suite.findall("testcase")
    skipped = sum(case.find("skipped") is not None for case in cases)
    if (
        not cases
        or len(cases) != int(suite.attrib["tests"])
        or skipped != int(suite.attrib["skipped"])
        or int(suite.attrib["errors"])
        or int(suite.attrib["failures"])
    ):
        raise ValueError("expected complete, successful pytest results")
    duration = suite.attrib["time"]
    _seconds(duration)
    for case in cases:
        if not case.attrib["classname"].strip() or not case.attrib["name"].strip():
            raise ValueError("missing testcase identity")
        _seconds(case.attrib["time"])
        if case.find(".//failure") is not None or case.find(".//error") is not None:
            raise ValueError("unexpected failed testcase")
    return cases, skipped, duration


def merge_reports(reports: Path) -> Element:
    """Preserve testcases and label the sum of their groups' elapsed times."""
    root = Element("testsuites", {"name": "pytest tests"})
    suite = SubElement(root, "testsuite", {"name": "pytest", "errors": "0", "failures": "0"})
    properties = SubElement(suite, "properties")
    SubElement(properties, "property", {"name": "duration_semantics", "value": DURATION_SEMANTICS})
    seen: dict[tuple[str, str], str] = {}
    skipped = 0
    durations = []
    for group in GROUPS:
        try:
            cases, group_skips, duration = _read_group(reports / group / "test-results.xml")
        except (OSError, ParseError, KeyError, ValueError) as exc:
            raise ValueError(f"{group}: {exc}") from exc
        for case in cases:
            key = case.attrib["classname"], case.attrib["name"]
            if key in seen:
                raise ValueError(f"Duplicate testcase in {seen[key]} and {group}")
            seen[key] = group
        SubElement(
            properties,
            "property",
            {"name": f"group.{group}.pytest_elapsed_seconds", "value": duration},
        )
        suite.extend(cases)
        skipped += group_skips
        durations.append(_seconds(duration))

    suite.set("tests", str(len(seen)))
    suite.set("skipped", str(skipped))
    try:
        total_duration = math.fsum(durations)
    except OverflowError as exc:
        raise ValueError("invalid aggregate duration in JUnit") from exc
    suite.set("time", f"{total_duration:.3f}")
    return root


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        root = merge_reports(args.reports)
    except ValueError as exc:
        parser.error(str(exc))
    ElementTree(root).write(args.output, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
