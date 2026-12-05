"""All browser tests belong to exactly one required group, including new files."""

import json
from pathlib import Path

import pytest

from scripts.e2e_groups import audit_reports, group_for_path

SHA = "a" * 40


def reports(directory: Path) -> None:
    for browser in ("chromium", "firefox"):
        nodes = [f"tests/e2e/test_sample_{i}.py::test_example[{browser}]" for i in range(1, 5)]
        for group in range(5):
            (directory / f"{browser}-{group}.json").write_text(
                json.dumps(
                    {
                        "sha": SHA,
                        "browser": browser,
                        "group": group,
                        "all_nodeids": nodes,
                        "selected_nodeids": nodes if group == 0 else [nodes[group - 1]],
                    }
                )
            )


def test_known_and_new_modules_have_deterministic_groups() -> None:
    assert group_for_path("tests/e2e/test_import.py", {"tests/e2e/test_import.py": 4}) == 4
    assignments = [group_for_path(f"tests/e2e/test_new_{i}.py", {}) for i in range(100)]
    assert set(assignments) == {1, 2, 3, 4}
    assert assignments == [group_for_path(f"tests/e2e/test_new_{i}.py", {}) for i in range(100)]


def test_complete_eight_groups_are_verified(tmp_path: Path) -> None:
    reports(tmp_path)
    assert audit_reports(tmp_path, SHA)["groups"] == 8


@pytest.mark.parametrize(
    "damage", ["missing", "overlap", "omission", "stale", "collection", "empty"]
)
def test_missing_duplicate_or_stale_coverage_blocks_green(tmp_path: Path, damage: str) -> None:
    reports(tmp_path)
    target = tmp_path / "firefox-4.json"
    data = json.loads(target.read_text())
    if damage == "missing":
        target.unlink()
    else:
        if damage == "stale":
            data["sha"] = "b" * 40
        elif damage == "overlap":
            data["selected_nodeids"] = [data["all_nodeids"][0]]
        elif damage in {"omission", "empty"}:
            data["selected_nodeids"] = []
        else:
            data["all_nodeids"] = data["all_nodeids"][:-1]
        target.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        audit_reports(tmp_path, SHA)
