"""Targeted browser fixture timing driver and opt-in pytest probe."""

from __future__ import annotations

import functools
import json
import os
import subprocess
import sys
from pathlib import Path
from time import perf_counter

import pytest
from defusedxml.ElementTree import parse

CASES = (
    "test_health_page.py::TestHealthPage::test_health_renders_stable_shell",
    "test_dashboard_page.py::TestDashboardPage::test_dashboard_renders_mission_control_regions",
    "test_auth_flows.py::TestLoginFlow::test_login_with_valid_credentials",
    "test_series_page.py::TestSeriesPage::test_view_toggle_tooltip_renders_on_hover",
    "test_import_review_workspace.py::test_choose_issue_button_toggles_the_inline_issue_list",
    "test_pending_story_arc_results.py::test_open_and_save_local_arc_during_search",
    "test_series_propagation_resume.py::test_changed_file_after_restart_can_be_reviewed_and_left_out_of_the_next_write",
    "test_setup_wizard_page.py::TestSetupWizardPage::test_setup_wizard_renders_current_shell_without_framework_assets",
    "test_live_server_seed.py::test_library_seed_uses_live_servers_database_loop",
)
TRIALS = (
    ("chromium", 1, "before"),
    ("chromium", 1, "after"),
    ("firefox", 1, "after"),
    ("firefox", 1, "before"),
    ("firefox", 2, "before"),
    ("firefox", 2, "after"),
    ("chromium", 2, "after"),
    ("chromium", 2, "before"),
)


def _record(phase: str, duration: float, **fields: object) -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return
    path = Path(os.environ["BROWSER_PROFILE_PHASES"]) / f"{worker}.jsonl"
    with path.open("a", encoding="utf-8") as report:
        row = {"phase": phase, "seconds": duration, **fields}
        report.write(json.dumps(row) + "\n")


def pytest_collection_modifyitems(items):
    if not items:
        return
    fixtures = sys.modules["tests.e2e.conftest"]
    run = fixtures.subprocess.run

    @functools.wraps(run)
    def timed_run(argv, *args, **kwargs):
        if (
            isinstance(argv, list)
            and argv[1:3] == ["-m", "alembic"]
            and argv[-2:] == ["upgrade", "head"]
        ):
            start = perf_counter()
            db_url = kwargs.get("env", {}).get("PULLBOX_DB_URL", "")
            try:
                return run(argv, *args, **kwargs)
            finally:
                _record(
                    "migration",
                    perf_counter() - start,
                    template=db_url.endswith("/head.db"),
                    node=os.environ.get("PYTEST_CURRENT_TEST", ""),
                )
        return run(argv, *args, **kwargs)

    ready = fixtures._wait_for_server

    @functools.wraps(ready)
    def timed_ready(*args, **kwargs):
        start = perf_counter()
        try:
            return ready(*args, **kwargs)
        finally:
            _record(
                "server-ready",
                perf_counter() - start,
                node=os.environ.get("PYTEST_CURRENT_TEST", ""),
            )

    fixtures.subprocess.run = timed_run
    fixtures._wait_for_server = timed_ready


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef, request):
    start = perf_counter()
    yield
    if fixturedef.argname in {
        "live_server",
        "first_run_server",
        "seeded_server",
        "auth_session_cookie",
    }:
        _record(
            "fixture",
            perf_counter() - start,
            fixture=fixturedef.argname,
            owner=fixturedef.func.__module__,
            node=os.environ.get("PYTEST_CURRENT_TEST", ""),
        )


def pytest_runtest_logreport(report):
    _record(report.when, report.duration, node=report.nodeid, outcome=report.outcome)


def _host_sample(cpus: list[int]) -> dict[str, object]:
    stats = Path("/proc/stat").read_text(encoding="utf-8").splitlines()
    labels = {f"cpu{cpu}" for cpu in cpus}
    return {
        "loadavg": os.getloadavg(),
        "cpu_ticks": {
            row[0]: list(map(int, row[1:9]))
            for line in stats
            if (row := line.split()) and row[0] in labels
        },
        "pressure": {
            kind: Path(f"/proc/pressure/{kind}").read_text(encoding="utf-8")
            for kind in ("cpu", "memory", "io")
            if Path(f"/proc/pressure/{kind}").is_file()
        },
    }


def _trial(root: Path, cpus: list[int], browser: str, repeat: int, version: str) -> bool:
    label = f"{browser}-{repeat}-{version}"
    work = root / "trials" / label
    phases = root / "results" / label
    work.mkdir(parents=True)
    phases.mkdir()
    source = root / version
    env = {key: val for key, val in os.environ.items() if not key.startswith("PULLBOX_")}
    env.update(
        PYTHONPATH=os.pathsep.join((str(source / "src"), str(source), str(Path(__file__).parent))),
        RUNNER_TEMP=str(work),
        PULLBOX_SECRET_KEY="test-ci-key",
        PULLBOX_DATA_API_BASE_URL="http://127.0.0.1:1",
        PULLBOX_STARTUP_UPDATE_CHECK_ENABLED="false",
        PULLBOX_RATE_LIMIT_ENABLED="false",
        BROWSER_PROFILE_PHASES=str(phases),
    )
    args = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "browser_fixture_profile",
        "-p",
        "no:cacheprovider",
        "-n",
        "3",
        "--dist=worksteal",
        "--browser",
        browser,
        "--video",
        "off",
        "--basetemp",
        str(work / "pytest"),
        "--output",
        str(work / "playwright"),
        "--junitxml",
        str(phases / "junit.xml"),
        "--tb=short",
        "-q",
        *(f"tests/e2e/{case}" for case in CASES),
    ]
    print(f"Starting {label}", flush=True)
    host_start = _host_sample(cpus)
    start = perf_counter()
    log = phases / "pytest.log"
    with log.open("w", encoding="utf-8") as output:
        result = subprocess.run(
            args, cwd=source, env=env, stdout=output, stderr=subprocess.STDOUT, check=False
        )
    elapsed = perf_counter() - start
    junit = phases / "junit.xml"
    cases = list(parse(junit).iter("testcase")) if junit.is_file() else []
    passed = sum(
        not any(case.find(tag) is not None for tag in ("failure", "error", "skipped"))
        for case in cases
    )
    (phases / "trial.json").write_text(
        json.dumps(
            {
                "label": label,
                "browser": browser,
                "repeat": repeat,
                "version": version,
                "workers": 3,
                "cpus": cpus,
                "seconds": elapsed,
                "exit": result.returncode,
                "passed": passed,
                "host_start": host_start,
                "host_end": _host_sample(cpus),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"{label}: {passed}/{len(CASES)} passed in {elapsed:.2f}s", flush=True)
    if result.returncode or passed != len(CASES):
        print("\n".join(log.read_text(encoding="utf-8").splitlines()[-45:]), flush=True)
        return False
    return True


def main(root: Path) -> int:
    cpus = sorted(os.sched_getaffinity(0))[:4]
    if len(cpus) != 4:
        raise SystemExit("The probe needs four available CPUs for matched runs.")
    os.sched_setaffinity(0, cpus)
    print(
        f"Runner {os.environ.get('RUNNER_NAME', 'local')}, probe CPUs {cpus}, one competing CPU",
        flush=True,
    )
    load = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, sys\nos.sched_setaffinity(0, {int(sys.argv[1])})\n"
            "while True:\n    sum(range(20000))",
            str(cpus[0]),
        ]
    )
    ok = True
    try:
        for browser, repeat, version in TRIALS:
            ok = _trial(root, cpus, browser, repeat, version) and ok
            if load.poll() is not None:
                raise RuntimeError("The matched CPU load exited during the probe")
    finally:
        load.terminate()
        load.wait()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]).resolve()))
