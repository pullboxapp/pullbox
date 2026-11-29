"""Render the shipped Compose examples, without a daemon, service or operator environment."""

import json
import os
import subprocess
from pathlib import Path

import pytest

import pullbox
from pullbox.config import PullboxSettings

DOCKER_DIR = Path(__file__).resolve().parents[2] / "docker"
FLAGS = (
    "PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED",
    "PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED",
    "PULLBOX_METADATA_PAIRED_CONVERSION_WRITER_ENABLED",
    "PULLBOX_METADATA_PAIRED_DOWNLOAD_WRITER_ENABLED",
    "PULLBOX_METADATA_PAIRED_DIRECT_WRITER_ENABLED",
    "PULLBOX_METADATA_GCD_API_V2_ENABLED",
)
RELEASE_DEFAULTS = {
    "PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED",
    "PULLBOX_METADATA_GCD_API_V2_ENABLED",
}


@pytest.mark.parametrize(
    "example",
    [
        "docker-compose.yml",
        "docker-compose.dev.yml",
        "docker-compose.prod-test.yml",
        "docker-compose.postgres.yml",
    ],
)
@pytest.mark.parametrize(
    "selected", ["defaults", "blank", "opt_out", "hide_gcd", "read_only", "nonexperimental", *FLAGS]
)
def test_compose_metadata_flags_are_independent(
    docker_cli, tmp_path, example, selected, monkeypatch
):
    env_file = tmp_path / ".env"
    env = (DOCKER_DIR / ".env.example").read_text()
    enabled = set(FLAGS[:-1]) if selected == "nonexperimental" else {selected} & set(FLAGS)
    disabled = {
        "opt_out": RELEASE_DEFAULTS,
        "hide_gcd": {"PULLBOX_METADATA_GCD_API_V2_ENABLED"},
        "read_only": {"PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED"},
        "nonexperimental": {"PULLBOX_METADATA_GCD_API_V2_ENABLED"},
    }.get(selected, set())
    env += "\nSHARED_ENV_MARKER=belongs-to-another-service\n"
    if example == "docker-compose.postgres.yml":
        env += (
            "PULLBOX_PG_ADMIN_PASSWORD=render-only-admin\nPULLBOX_PG_APP_PASSWORD=render-only-app\n"
        )
    for flag in FLAGS:
        if flag in enabled:
            env += f"{flag}=true\n"
        elif selected == "blank":
            env += f"{flag}=\n"
        elif flag in disabled:
            env += f"{flag}=false\n"
    env_file.write_text(env)
    result = subprocess.run(
        [
            docker_cli,
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(DOCKER_DIR / example),
            "config",
            "--format",
            "json",
        ],
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    runtime = json.loads(result.stdout)["services"]["pullbox"]["environment"]
    assert "SHARED_ENV_MARKER" not in runtime
    for flag in FLAGS:
        monkeypatch.delenv(flag, raising=False)
        if runtime.get(flag) is not None:
            monkeypatch.setenv(flag, runtime[flag])
    for version in ("2.0.0-dev", "2.0.0"):
        monkeypatch.setattr(pullbox, "__version__", version)
        settings = PullboxSettings(_env_file=None)
        for flag in FLAGS:
            release_default = (
                flag in RELEASE_DEFAULTS and version == "2.0.0" and flag not in disabled
            )
            assert getattr(settings, flag.removeprefix("PULLBOX_").lower()) is (
                flag in enabled or release_default
            ), f"{example}: {version}: {flag}"
