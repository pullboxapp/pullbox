"""Exercise local scan gates without Docker, network access, or real findings."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BASE_SHA = "1" * 40
STUB = """#!/bin/sh
command_name=${0##*/}
printf '%s %s\\n' "$command_name" "$*" >> "$SCAN_TRACE"
case "$command_name" in
    git) printf '%s\\n' "$BASE_SHA"; exit "$BASE_STATUS" ;;
    gitleaks)
        if [ "$1" = dir ]; then exit "$DIR_STATUS"; fi
        exit "$HISTORY_STATUS"
        ;;
    docker) exit "$RUNTIME_STATUS" ;;
    grype) exit "$GRYPE_STATUS" ;;
esac
"""


def _environment(tmp_path: Path, **statuses: int) -> dict[str, str]:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("git", "gitleaks", "docker", "grype", "bash"):
        stub = binaries / name
        stub.write_text(STUB, encoding="utf-8")
        stub.chmod(0o755)
    return {
        "PATH": str(binaries),
        "SCAN_TRACE": str(tmp_path / "commands.log"),
        "BASE_SHA": BASE_SHA,
        **dict.fromkeys(
            ("BASE_STATUS", "DIR_STATUS", "HISTORY_STATUS", "RUNTIME_STATUS", "GRYPE_STATUS"),
            "0",
        ),
        **{key: str(value) for key, value in statuses.items()},
    }


@pytest.mark.parametrize("base_ref", [None, "origin/main"])
def test_secret_scan_covers_worktree_and_resolved_commit_range(
    tmp_path: Path, base_ref: str | None
) -> None:
    env = _environment(tmp_path)
    bash = shutil.which("bash")
    assert bash is not None
    command = [bash, str(ROOT / "scripts/run_secret_scans.sh"), "gitleaks"]
    if base_ref:
        command.append(base_ref)
    result = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10, check=False
    )

    assert result.returncode == 0, result.stderr
    assert Path(env["SCAN_TRACE"]).read_text().splitlines() == [
        f"git rev-parse --verify --end-of-options {base_ref or 'origin/develop'}^{{commit}}",
        "gitleaks dir . --no-banner --redact --timeout=300",
        f"gitleaks git . --log-opts=--no-merges {BASE_SHA}..HEAD "
        "--no-banner --redact --timeout=300",
    ]


@pytest.mark.parametrize(
    ("failure", "expected_commands"),
    [("BASE_STATUS", 1), ("DIR_STATUS", 2), ("HISTORY_STATUS", 3)],
)
def test_secret_scan_fails_closed(tmp_path: Path, failure: str, expected_commands: int) -> None:
    env = _environment(tmp_path, **{failure: 7})
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, str(ROOT / "scripts/run_secret_scans.sh"), "gitleaks"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 7
    assert len(Path(env["SCAN_TRACE"]).read_text().splitlines()) == expected_commands


@pytest.mark.parametrize("failure", [None, "RUNTIME_STATUS", "GRYPE_STATUS"])
def test_docker_security_runs_before_smoke_and_stops_on_failure(
    tmp_path: Path, failure: str | None
) -> None:
    env = _environment(tmp_path, **({failure: 7} if failure else {}))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "verify_container_security_runtime.py").touch()
    # A harmless downstream recipe makes ordering observable without a smoke container.
    makefile = tmp_path / "Makefile"
    makefile.write_text(
        f"include {ROOT / 'Makefile'}\n"
        "docker-smoke:\n\t@printf 'smoke-started\\n' >> \"$$SCAN_TRACE\"\n"
    )
    make = shutil.which("make")
    assert make is not None
    result = subprocess.run(
        [make, "-s", "-o", "docker-build-check", "docker-smoke", "GRYPE=grype"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    commands = Path(env["SCAN_TRACE"]).read_text().splitlines()
    runtime = "docker run --rm -i --entrypoint python pullbox:local -"
    scan = "grype docker:pullbox:local --config .grype-ci.yaml --fail-on high --output table"
    assert runtime in commands
    if failure == "RUNTIME_STATUS":
        assert commands[-1] == runtime
        assert scan not in commands
    else:
        assert commands.index(runtime) < commands.index(scan)
        assert commands.index("bash scripts/check_ci_grype_review.sh") < commands.index(scan)
    assert (result.returncode == 0) == (failure is None)
    assert (commands[-1] == "smoke-started") == (failure is None)


def test_local_and_remote_scanners_share_pins_and_blocking_policy() -> None:
    installer = (ROOT / "scripts/install_ci_tool.sh").read_text()
    assert 'version="0.110.0"' in installer
    for name in ("docker-validate.yml", "docker-release.yml"):
        workflow = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        scans = [
            step["with"]
            for job in workflow["jobs"].values()
            for step in job.get("steps", [])
            if step.get("uses", "").startswith("anchore/scan-action@")
        ]
        assert scans
        for scan in scans:
            assert scan["grype-version"] == "v0.110.0"
            assert scan["fail-build"] is True
            assert scan["severity-cutoff"] == "high"
            if name == "docker-validate.yml":
                assert scan["config"] == ".grype-ci.yaml"
                steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
                guard = next(
                    i
                    for i, s in enumerate(steps)
                    if s.get("run") == "bash scripts/check_ci_grype_review.sh"
                )
                assert guard < next(i for i, s in enumerate(steps) if s.get("with") is scan)
            else:
                assert scan["config"] == ".grype.yaml"
    makefile = (ROOT / "Makefile").read_text()
    assert 'bash scripts/run_secret_scans.sh "$(GITLEAKS)" "$(SECRET_SCAN_BASE)"' in makefile


def test_grype_exceptions_match_the_reviewed_ci_inventory() -> None:
    config_text = (ROOT / ".grype-ci.yaml").read_text()
    config = yaml.safe_load(config_text)
    expected = (
        {
            (cve, name, "14.2.0-19+deb13u0+dhi9")
            for cve in ("CVE-2026-102010", "CVE-2026-95619")
            for name in ("gcc-14-base", "libgcc-s1", "libstdc++6")
        }
        | {("CVE-2026-84243", "libc6", "2.41-12+deb13u5+dhi1")}
        | {
            (f"CVE-2026-{num}", "libexpat1", "2.9.0-1~deb13u1+dhi3")
            for num in (113351, 115506, 117610, 118370, 137992)
        }
        | {
            (f"CVE-2026-{num}", "libsqlite3-0", "3.46.1-7+deb13u2+dhi4")
            for num in (119373, 119374, 119379)
        }
        | {
            (f"CVE-2026-{num}", name, "3.5.9-1~deb13u1+dhi2")
            for num in (107493, 107494, 107496, 121482, 124709, 84786, 88823, 95691, 95692)
            for name in ("libssl3t64", "openssl", "openssl-provider-legacy")
        }
        | {
            (cve, "libuuid1", "2.41.5-0+deb13u1+dhi3")
            for cve in ("CVE-2026-76642", "CVE-2026-78408", "CVE-2026-78409", "CVE-2026-78410")
        }
        | {
            ("CVE-2025-69720", name, "6.5+20250216-2+deb13u0+dhi5")
            for name in ("libncursesw6", "libtinfo6", "ncurses-base", "ncurses-bin")
        }
    )
    entries = config["ignore"]
    assert len(entries) == len(expected) == 50
    assert {
        (entry["vulnerability"], entry["package"]["name"], entry["package"]["version"])
        for entry in entries
    } == {
        (cve, "^" + re.escape(name).replace(r"\-", "-") + "$", version)
        for cve, name, version in expected
    }
    for entry in entries:
        assert set(entry) == {"vulnerability", "package", "fix-state"}
        assert entry["fix-state"] in {"not-fixed", "wont-fix"}
        assert set(entry["package"]) == {"name", "version", "type"}
        assert entry["package"]["type"] == "deb"
        pattern = entry["package"]["name"]
        name = next(name for _cve, name, _version in expected if re.search(pattern, name))
        assert not re.search(pattern, "other-" + name)
        assert not re.search(pattern, name + "-dev")
        if name == "libstdc++6":
            assert not re.search(pattern, "libstdcc6")
    assert "Approved by Adam Hernandez on 2026-12-01 for shared CI only" in config_text
    assert "Re-review by 2026-12-08 or the next base-image refresh" in config_text
    assert "Accepted risk, NOT fixes or false-positive claims" in config_text
    assert "dependency reachability remains unproven" in config_text


def test_obsolete_container_exceptions_do_not_hide_regressions() -> None:
    config = yaml.safe_load((ROOT / ".grype-ci.yaml").read_text())
    for entry in config["ignore"]:
        pattern = entry["package"]["name"]
        for name in ("python", "libexpat1-dev", "libssl-dev", "libc6-dev", "zlib1g", "zlib1g-dev"):
            assert not re.search(pattern, name)


@pytest.mark.parametrize(
    ("day", "changed", "allowed"),
    [
        ("2026-12-08", "", True),
        ("2026-12-09", "", False),
        ("2026-12-08", "runtime", False),
        ("2026-12-08", "builder", False),
        ("2026-12-08", "dockerfile", False),
    ],
)
def test_temporary_ci_inventory_requires_current_review(
    tmp_path: Path, day: str, changed: str, allowed: bool
) -> None:
    bins = tmp_path / "bin"
    bins.mkdir()
    date = bins / "date"
    date.write_text(f"#!/bin/sh\necho {day}\n")
    date.chmod(0o755)
    runtime = "814e5be216d2488f8df21303580f18d05273068841f0de5e1676e215c074ac5d"
    builder = "7bf1aa8dfe7e482756010c0eb3c343b51fb0d88492c73019d08ee314ed316f0e"
    docker = bins / "docker"
    docker.write_text(
        '#!/bin/sh\ncase "$4" in\n'
        f" *-dev) echo sha256:{'0' * 64 if changed == 'builder' else builder};;\n"
        f" *) echo sha256:{'0' * 64 if changed == 'runtime' else runtime};;\nesac\n"
    )
    docker.chmod(0o755)
    (tmp_path / "docker").mkdir()
    dockerfile = (ROOT / "docker/Dockerfile").read_text()
    if changed == "dockerfile":
        dockerfile += "\nFROM different-base\n"
    (tmp_path / "docker/Dockerfile").write_text(dockerfile)
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, str(ROOT / "scripts/check_ci_grype_review.sh")],
        cwd=tmp_path,
        env={"PATH": f"{bins}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert (result.returncode == 0) is allowed, result.stderr
    if changed:
        assert "changed" in result.stderr
