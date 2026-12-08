"""Pin the common Python shard concurrency and diagnostic settings."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def test_worker_setting_applies_to_every_python_shard_and_audit() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    events = workflow.get("on", workflow.get(True))
    workers = events["workflow_dispatch"]["inputs"]["pytest_workers"]
    assert workers.get("type") == "choice"
    assert workers.get("options") == ["auto", "5", "6"]
    assert workers.get("default") == "auto"
    assert workflow["env"]["PYTEST_WORKERS"] == (
        "${{ github.event_name == 'workflow_dispatch' "
        "&& inputs.pytest_workers != 'auto' && inputs.pytest_workers || '3' }}"
    )
    jobs = workflow["jobs"]
    for version in ("312", "313", "314"):
        steps = jobs[f"test-python{version}-groups"]["steps"]
        run = next(step for step in steps if step.get("name") == "Run Python group with coverage")
        assert "PYTEST_WORKERS" not in run["env"]
        assert '-n "${PYTEST_WORKERS}"' in run["run"]
        assert "--durations=25" in run["run"]
        assert "faulthandler_timeout=180" in run["run"]
        assert not run.get("continue-on-error", False)
