"""Payload and package-inventory contracts for the narrow DHI security overlay."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/stage_runtime_openssl.py"
PACKAGES = ("libssl3t64", "openssl", "openssl-provider-legacy")
VERSION = "3.5.10-1~deb13u1"


def _status(name: str, version: str, arch: str = "arm64") -> str:
    return (
        f"Package: {name}\nStatus: install ok installed\nArchitecture: {arch}\n"
        f"Version: {version}\nDescription: Fixture\n"
    )


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    source, base, output = tmp_path / "source", tmp_path / "base-status", tmp_path / "overlay"
    info = source / "var/lib/dpkg/info"
    info.mkdir(parents=True)
    (source / "var/lib/dpkg/status").write_text(
        "\n".join(_status(name, VERSION) for name in (*PACKAGES, "compiler"))
    )
    base.write_text("\n".join(_status(name, "old") for name in (*PACKAGES, "libc6")))
    base_info = base.parent / "info"
    base_info.mkdir()
    paths = {
        "libssl3t64": [
            "/usr/lib/aarch64-linux-gnu/libssl.so.3",
            "/usr/lib/aarch64-linux-gnu/libcrypto.so.3",
        ],
        "openssl": ["/usr/bin/openssl", "/etc/ssl/openssl.cnf"],
        "openssl-provider-legacy": ["/usr/lib/aarch64-linux-gnu/ossl-modules/legacy.so"],
    }
    for name, members in paths.items():
        checksums = []
        for member in members:
            file = source / member.lstrip("/")
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(f"patched {member}".encode())
            digest = hashlib.md5(file.read_bytes(), usedforsecurity=False).hexdigest()
            checksums.append(f"{digest}  {member.lstrip('/')}\n")
        (info / f"{name}.list").write_text("/usr\n" + "\n".join(members) + "\n")
        (base_info / f"{name}.list").write_text("/usr/\n" + "\n".join(members) + "\n")
        (info / f"{name}.md5sums").write_text("".join(checksums))
    (source / "usr/bin/compiler").write_text("must not ship")
    return source, base, output


def _run(roots: tuple[Path, Path, Path]) -> subprocess.CompletedProcess[str]:
    assert SCRIPT.exists(), "Stage real patched package files with their original dpkg inventory"
    source, base, output = roots
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--source",
            str(source),
            "--base-status",
            str(base),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def test_stages_complete_payload_without_copying_builder_tools(
    roots: tuple[Path, Path, Path],
) -> None:
    result = _run(roots)
    assert result.returncode == 0, result.stderr
    source, _base, output = roots
    assert (output / "usr/bin/openssl").read_bytes() == (source / "usr/bin/openssl").read_bytes()
    assert not (output / "usr/bin/compiler").exists()
    status = (output / "var/lib/dpkg/status").read_text()
    assert "Package: compiler" not in status
    assert _status("libc6", "old") in status
    for name in PACKAGES:
        assert _status(name, VERSION) in status
        assert (output / f"var/lib/dpkg/info/{name}.md5sums").is_file()
        assert (output / f"var/lib/dpkg/status.d/{name}").read_text().strip() == _status(
            name, VERSION
        ).strip()
    manifest = json.loads((output / "usr/share/pullbox/runtime-openssl.json").read_text())
    assert manifest["version"] == VERSION
    assert manifest["architecture"] == "arm64"
    assert set(manifest["packages"]) == set(PACKAGES)
    for path, checksum in manifest["files"].items():
        assert hashlib.sha256((output / path.lstrip("/")).read_bytes()).hexdigest() == checksum


@pytest.mark.parametrize(
    "change",
    ["old", "architecture", "missing", "checksum", "traversal", "duplicate", "unlisted", "stale"],
)
def test_invalid_overlay_fails_closed(roots: tuple[Path, Path, Path], change: str) -> None:
    source, base, _output = roots
    status = source / "var/lib/dpkg/status"
    if change == "old":
        status.write_text(status.read_text().replace(VERSION, "3.5.9"))
    elif change == "architecture":
        base.write_text(base.read_text().replace("arm64", "amd64"))
    elif change == "missing":
        (source / "usr/bin/openssl").unlink()
    elif change == "checksum":
        (source / "usr/bin/openssl").write_text("wrong payload")
    elif change == "traversal":
        (source / "var/lib/dpkg/info/openssl.list").write_text("/../../outside\n")
    elif change == "unlisted":
        listing = source / "var/lib/dpkg/info/openssl.list"
        listing.write_text(listing.read_text() + "/usr/bin/compiler\n")
    elif change == "stale":
        listing = base.parent / "info/openssl.list"
        listing.write_text(listing.read_text() + "/usr/bin/stale-openssl\n")
    else:
        status.write_text(status.read_text() + "\n" + _status("openssl", VERSION))
    assert _run(roots).returncode != 0


@pytest.mark.parametrize(
    "path",
    [
        "usr/lib/aarch64-linux-gnu/libssl.so.3",
        "var/lib/dpkg/status",
        "var/lib/dpkg/status.d/openssl",
        "var/lib/dpkg/info/openssl.md5sums",
    ],
)
def test_runtime_check_rejects_tampered_payload_or_inventory(
    roots: tuple[Path, Path, Path], path: str
) -> None:
    from scripts.verify_container_security_runtime import verify_openssl_files

    result = _run(roots)
    assert result.returncode == 0, result.stderr
    output = roots[2]
    assert verify_openssl_files(output)
    (output / path).write_text("changed after staging")
    with pytest.raises(SystemExit, match="payload or inventory changed"):
        verify_openssl_files(output)
