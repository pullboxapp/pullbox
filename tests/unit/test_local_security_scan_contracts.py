"""Exercise local scan gates without Docker, network access, or real findings."""

import json
import os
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
                assert scan["config"] == (
                    "${{ needs.build.outputs.edge-198 == 'true' "
                    "&& '.grype-ci.yaml' || '.grype.yaml' }}"
                )
    makefile = (ROOT / "Makefile").read_text()
    assert 'bash scripts/run_secret_scans.sh "$(GITLEAKS)" "$(SECRET_SCAN_BASE)"' in makefile


def test_single_edge_grant_requires_both_immutable_digest_scans() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/docker-release.yml").read_text())["jobs"]
    grant = next((s for s in jobs["build"]["steps"] if s.get("id") == "edge-198"), None)
    assert grant is not None, "the edge exception must be bound to the merged PR"
    assert "workflow_dispatch" in grant["if"] and "refs/heads/develop" in grant["if"]
    assert "pullboxapp/pullbox" in grant["if"] and "/pulls/200" in grant["run"]
    assert ".merge_commit_sha" in grant["run"] and '"$GITHUB_SHA"' in grant["run"]
    assert jobs["build"]["outputs"]["edge-198"] == "${{ steps.edge-198.outputs.approved }}"
    app_sha = "bfe720976d50c0a9f26c848039cf0d8c9dd0676a"
    assert f'bash scripts/check_edge_198_scope.sh {app_sha} "$GITHUB_SHA"' in grant["run"]
    sign_steps = jobs["sign"]["steps"]
    guard = next(s for s in sign_steps if s.get("run") == "bash scripts/check_ci_grype_review.sh")
    assert guard["if"] == "needs.build.outputs.edge-198 == 'true'"
    assert sign_steps.index(guard) < next(
        i for i, s in enumerate(sign_steps) if s["name"] == "Promote verified development image"
    )
    for arch in ("amd64", "arm64"):
        steps = jobs[f"build-{arch}"]["steps"]
        check = next(s for s in steps if "check_edge_198_digest.sh" in s.get("run", ""))
        assert check["if"] == "needs.build.outputs.edge-198 == 'true'"
        assert check["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        assert check["run"] == f"bash scripts/check_edge_198_digest.sh {arch}"
        assert steps.index(check) < next(
            i
            for i, s in enumerate(steps)
            if s.get("uses", "").startswith("actions/upload-artifact@")
        )


def test_edge_promotion_refreshes_both_native_scans_even_on_signing_only_retry() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/docker-release.yml").read_text())["jobs"]
    steps = jobs["sign"]["steps"]
    fresh = next(
        (
            step
            for step in steps
            if step.get("name") == "Refresh both edge inventories before promotion"
        ),
        None,
    )
    assert fresh is not None, "Retained build scans must not hide new CVEs or available fixes"
    assert fresh["if"] == "needs.build.outputs.edge-198 == 'true'"
    assert fresh["env"]["DIGEST"] == "${{ needs.push.outputs.image-digest }}"
    assert "bash scripts/check_edge_198_digest.sh amd64" in fresh["run"]
    assert "bash scripts/check_edge_198_digest.sh arm64" in fresh["run"]
    assert not fresh.get("continue-on-error", False)
    assert steps.index(fresh) > next(
        i
        for i, step in enumerate(steps)
        if step["name"] == "Authenticate to verify the reviewed DHI bases before promotion"
    )
    assert steps.index(fresh) > next(
        i for i, step in enumerate(steps) if step["name"] == "Verify published image signatures"
    )
    assert steps.index(fresh) < next(
        i for i, step in enumerate(steps) if step["name"] == "Promote verified development image"
    )


def test_next_edge_grant_is_bound_to_controls_with_unchanged_application() -> None:
    jobs = yaml.safe_load((ROOT / ".github/workflows/docker-release.yml").read_text())["jobs"]
    grant = next(s for s in jobs["build"]["steps"] if s.get("id") == "edge-198")
    assert "feature/ci-partial-reruns" in grant["run"]
    assert "/pulls/205" in grant["run"]
    assert '.base.ref == "develop"' in grant["run"]
    assert '.head.repo.full_name == "pullboxapp/pullbox"' in grant["run"]
    assert ".merged" in grant["run"]
    assert (
        "bash scripts/check_edge_discord_scope.sh "
        'a02f1f8e982f006b6691c82f4452b3f8546fb3a2 "$GITHUB_SHA"'
    ) in grant["run"]


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "critical",
        "fix",
        "extra",
        "missing",
        "version",
        "arch",
        "revision",
        "ci_policy",
        "openssl_regression",
    ],
)
def test_edge_digest_rejects_any_inventory_or_image_drift(tmp_path: Path, change: str) -> None:
    reviewed = ROOT / "tests/fixtures/security/edge-205.grype.yaml"
    findings = [
        {
            "artifact": {
                "type": rule["package"]["type"],
                "name": rule["package"]["name"][1:-1].replace("\\+", "+"),
                "version": rule["package"]["version"],
            },
            "vulnerability": {
                "id": rule["vulnerability"],
                "severity": "High",
                "fix": {"state": rule["fix-state"], "versions": []},
            },
        }
        for rule in yaml.safe_load(reviewed.read_text())["ignore"]
    ]
    if change == "critical":
        findings[0]["vulnerability"]["severity"] = "Critical"
    elif change == "fix":
        findings[0]["vulnerability"]["fix"]["versions"] = ["fixed"]
    elif change == "missing":
        findings.pop()
    elif change == "extra":
        findings.append(
            {**findings[0], "artifact": {**findings[0]["artifact"], "name": "unexpected"}}
        )
    elif change == "version":
        findings[0]["artifact"]["version"] += "-other"
    elif change == "openssl_regression":
        findings.append(
            {
                "artifact": {
                    "type": "deb",
                    "name": "libssl3t64",
                    "version": "3.5.9-1~deb13u1+dhi2",
                },
                "vulnerability": {
                    "id": "CVE-2026-107493",
                    "severity": "High",
                    "fix": {"state": "fixed", "versions": ["3.5.10-1~deb13u1"]},
                },
            }
        )
    report = {
        "descriptor": {"db": {"status": {"valid": True}}},
        "source": {
            "target": {
                "os": "linux",
                "architecture": "arm64" if change == "arch" else "amd64",
                "labels": {
                    "org.opencontainers.image.revision": "other"
                    if change == "revision"
                    else BASE_SHA
                },
            }
        },
        "matches": [],
        "ignoredMatches": findings,
    }
    (tmp_path / "report.json").write_text(json.dumps(report))
    shutil.copyfile(reviewed, tmp_path / ".grype-ci.yaml")
    if change == "ci_policy":
        with (tmp_path / ".grype-ci.yaml").open("a") as stream:
            stream.write("# unreviewed policy change\\n")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "check_ci_grype_review.sh").write_text("exit 0\n")
    (scripts / "install_ci_tool.sh").write_text('cp fake-grype "$2/grype"\n')
    scanner = tmp_path / "fake-grype"
    scanner.write_text("#!/bin/sh\ncat report.json\n")
    scanner.chmod(0o755)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/check_edge_198_digest.sh"), "amd64"],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_REF": "refs/heads/develop",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": BASE_SHA,
            "DIGEST": "sha256:" + "1" * 64,
            "GHCR_IMAGE": "example.invalid/pullbox",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if change == "none":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0


@pytest.mark.parametrize(
    "change",
    [
        "release_controls",
        "announcement",
        "rollback_mode",
        "rollback_route",
        "server_fixture",
        "ci_workflow",
        "readiness",
        "picker",
        "security_stage",
        "changelog",
        "unrelated_fixture",
        "product",
        "dockerfile",
        "policy",
        "wrong_parent",
        "wrong_head",
    ],
)
@pytest.mark.parametrize("guard", ["check_edge_198_scope.sh", "check_edge_discord_scope.sh"])
def test_edge_grant_requires_approved_source_scope(tmp_path: Path, change: str, guard: str) -> None:
    # A real commit hook exports GIT_DIR/INDEX_FILE; never pass it to fixture Git.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
    }

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "user.name=Test",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            cwd=tmp_path,
            env=env,
            text=True,
            timeout=10,
        ).strip()

    git("init", "-q")
    assert Path(git("rev-parse", "--show-toplevel")).resolve() == tmp_path.resolve()
    git("commit", "--allow-empty", "-qm", "qualified application")
    base = git("rev-parse", "HEAD")
    path = tmp_path / {
        "product": "src/pullbox/app.py",
        "dockerfile": "docker/Dockerfile",
        "announcement": "src/pullbox/edge_discord_notifications.py",
        "rollback_mode": "src/pullbox/services/import_workflow_state.py",
        "rollback_route": "src/pullbox/ui/import_routes.py",
        "server_fixture": "tests/e2e/conftest.py",
        "ci_workflow": ".github/workflows/ci.yml",
        "readiness": "scripts/wait_container_ready.py",
        "picker": "tests/e2e/test_native_orphan_recovery.py",
        "security_stage": "scripts/stage_runtime_openssl.py",
        "changelog": "CHANGELOG.md",
        "unrelated_fixture": "tests/e2e/test_series_detail.py",
        "policy": ".grype-ci.yaml",
    }.get(change, ".github/workflows/docker-release.yml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n")
    git("add", ".")
    git("commit", "-qm", "candidate")
    head = git("rev-parse", "HEAD")
    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts" / guard),
            head if change == "wrong_parent" else base,
            base if change == "wrong_head" else head,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    allowed = change == "release_controls" or (
        change in {"ci_workflow", "dockerfile", "policy", "readiness", "picker", "security_stage"}
        and guard == "check_edge_discord_scope.sh"
    )
    assert (result.returncode == 0) == allowed, result.stderr


@pytest.mark.parametrize(
    "damage", ["none", "product_in_parent", "product_in_head", "wrong_parent", "wrong_head"]
)
def test_edge_tag_repair_preserves_application_baseline_and_pins_parent(
    tmp_path: Path, damage: str
) -> None:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
    }

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "user.name=Test",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgSign=false",
                *args,
            ],
            cwd=tmp_path,
            env=env,
            text=True,
            timeout=10,
        ).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-qm", "approved application")
    base = git("rev-parse", "HEAD")
    workflow = tmp_path / ".github/workflows/docker-release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("approved controls\n")
    product = tmp_path / "src/pullbox/app.py"
    if damage == "product_in_parent":
        product.parent.mkdir(parents=True)
        product.write_text("unapproved product change\n")
    git("add", ".")
    git("commit", "-qm", "approved controls parent")
    parent = git("rev-parse", "HEAD")
    workflow.write_text("tag output repair\n")
    if damage == "product_in_head":
        product.parent.mkdir(parents=True)
        product.write_text("unapproved product change\n")
    git("add", ".")
    git("commit", "-qm", "candidate repair")
    head = git("rev-parse", "HEAD")
    result = subprocess.run(
        [
            "bash",
            str(ROOT / "scripts/check_edge_discord_scope.sh"),
            base,
            parent if damage == "wrong_head" else head,
            base if damage == "wrong_parent" else parent,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert (result.returncode == 0) == (damage == "none"), result.stderr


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
            for num in (113351, 115506, 117610, 118370, 137992, 141595, 141596)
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
    # Fixed OpenSSL packages must not retain even dormant exceptions.
    expected = {
        row
        for row in expected
        if row[1] not in {"libssl3t64", "openssl", "openssl-provider-legacy"}
    }
    entries = config["ignore"]
    assert (ROOT / "tests/fixtures/security/edge-205.grype.yaml").read_bytes() == (
        ROOT / ".grype-ci.yaml"
    ).read_bytes()
    assert len(entries) == len(expected) == 25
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
        if entry["vulnerability"] in {"CVE-2026-141595", "CVE-2026-141596"}:
            assert entry["fix-state"] == "not-fixed"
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
