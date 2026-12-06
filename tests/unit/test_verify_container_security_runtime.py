"""Tests for container runtime security assertions."""

from __future__ import annotations

import hashlib
import json
import os
import pyexpat
import shutil
from typing import TYPE_CHECKING

import PIL
import pytest

from scripts import verify_container_security_runtime as runtime
from scripts.verify_container_security_runtime import verify_expat_version

if TYPE_CHECKING:
    from pathlib import Path

OPENSSL_DEB = "3.5.10-1~deb13u1"
PACKAGES = ("libssl3t64", "openssl", "openssl-provider-legacy")
TRIPLETS = {"amd64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}
MANIFEST_PATH = "usr/share/pullbox/runtime-openssl.json"


@pytest.mark.parametrize("version", ["OpenSSL 3.5.10 3 Dec 2026", "OpenSSL 3.6.0"])
def test_accepts_patched_loaded_openssl_version(version: str) -> None:
    check = getattr(runtime, "verify_openssl_version", None)
    assert callable(check), "Verify the loaded OpenSSL version"
    check(version)


@pytest.mark.parametrize("version", ["OpenSSL 3.5.9", "OpenSSL 3.5.10-dev", "LibreSSL 4.0.0"])
def test_rejects_unpatched_loaded_openssl_version(version: str) -> None:
    check = getattr(runtime, "verify_openssl_version", None)
    assert callable(check), "Verify the loaded OpenSSL version"
    with pytest.raises(SystemExit, match=r"OpenSSL 3\.5\.10"):
        check(version)


@pytest.mark.parametrize("version", ["13.0.0", "13.0.0.post1", "13.1.2"])
def test_accepts_patched_pillow_release(version: str) -> None:
    check = getattr(runtime, "verify_pillow_version", None)
    assert callable(check), "Verify the loaded Pillow release"
    check(version)


@pytest.mark.parametrize("version", ["12.3.0", "13.0.0rc1", "13.0.0.dev0", "unknown"])
def test_rejects_old_or_prerelease_pillow(version: str) -> None:
    check = getattr(runtime, "verify_pillow_version", None)
    assert callable(check), "Verify the loaded Pillow release"
    with pytest.raises(SystemExit, match=r"Pillow 13\.0"):
        check(version)


@pytest.mark.parametrize(
    ("uid", "gid", "tool", "violation"),
    [
        (65532, 65532, None, None),
        (0, 0, None, "UID/GID"),
        (65532, 0, None, "UID/GID"),
        (65532, 65532, "apt", "Builder tool"),
    ],
)
def test_runtime_hardening(
    monkeypatch: pytest.MonkeyPatch, uid: int, gid: int, tool: str | None, violation: str | None
) -> None:
    check = getattr(runtime, "verify_runtime_hardening", None)
    assert callable(check), "Preserve the final container's hardened runtime"
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    monkeypatch.setattr(os, "getegid", lambda: gid)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if tool == name else None)
    if violation is None:
        check()
        return
    with pytest.raises(SystemExit, match=violation):
        check()


def _overlay(root: Path, architecture: str, installed_version: str = OPENSSL_DEB) -> set[str]:
    libdir = f"/usr/lib/{TRIPLETS[architecture]}"
    libraries = {f"{libdir}/libssl.so.3", f"{libdir}/libcrypto.so.3"}
    files = dict.fromkeys(
        libraries | {"/usr/bin/openssl", f"{libdir}/ossl-modules/legacy.so"},
        b"reviewed fixture payload",
    )
    dpkg_records: list[str] = []
    for package in PACKAGES:
        record = (
            f"Package: {package}\nStatus: install ok installed\n"
            f"Architecture: {architecture}\nVersion: {installed_version}\n"
        )
        dpkg_records.append(record)
        files[f"/var/lib/dpkg/status.d/{package}"] = record.encode()
    files["/var/lib/dpkg/status"] = "\n".join(dpkg_records).encode()
    for path, content in files.items():
        target = root / path.removeprefix("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    link = root / f"{libdir.removeprefix('/')}/libcrypto.so"
    link.symlink_to("libcrypto.so.3")
    manifest = root / MANIFEST_PATH
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                "architecture": architecture,
                "version": OPENSSL_DEB,
                "packages": PACKAGES,
                "files": {
                    path: hashlib.sha256(content).hexdigest() for path, content in files.items()
                },
                "links": {f"{libdir}/libcrypto.so": "libcrypto.so.3"},
            }
        ),
        encoding="utf-8",
    )
    return libraries


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_accepts_reviewed_package_inventory_and_payload(tmp_path: Path, architecture: str) -> None:
    check = getattr(runtime, "verify_openssl_files", None)
    assert callable(check), "Verify both the runtime package inventory and payload"
    expected = _overlay(tmp_path, architecture)
    assert check(tmp_path) == expected


@pytest.mark.parametrize(
    "changed",
    [
        "usr/lib/x86_64-linux-gnu/libssl.so.3",
        "var/lib/dpkg/status.d/openssl",
        "var/lib/dpkg/status",
    ],
)
def test_rejects_modified_overlay_hashes(tmp_path: Path, changed: str) -> None:
    check = getattr(runtime, "verify_openssl_files", None)
    assert callable(check), "Verify both the runtime package inventory and payload"
    _overlay(tmp_path, "amd64")
    (tmp_path / changed).write_bytes(b"different from reviewed payload")
    with pytest.raises(SystemExit, match="payload or inventory changed"):
        check(tmp_path)


def test_rejects_old_dpkg_records_even_with_matching_hashes(tmp_path: Path) -> None:
    check = getattr(runtime, "verify_openssl_files", None)
    assert callable(check), "Verify the installed package version"
    _overlay(tmp_path, "amd64", installed_version="3.5.9-1~deb13u1+dhi2")
    with pytest.raises(SystemExit, match="installed OpenSSL package"):
        check(tmp_path)


@pytest.mark.parametrize(
    "alternate", ["/venv/lib/libssl.so.3", "/usr/lib/libssl.so.3 (deleted)", ""]
)
def test_rejects_unreviewed_or_incomplete_loaded_library_maps(alternate: str) -> None:
    check = getattr(runtime, "verify_loaded_openssl", None)
    assert callable(check), "Verify exactly which OpenSSL files Python loaded"
    expected = {"/usr/lib/libssl.so.3", "/usr/lib/libcrypto.so.3"}
    control = (
        "001-002 r-xp 0000 00:00 1 /usr/lib/libssl.so.3\n"
        "002-003 r-xp 0000 00:00 2 /usr/lib/libcrypto.so.3"
    )
    check(control, expected)
    with pytest.raises(SystemExit, match="unreviewed copy of OpenSSL"):
        check(control.replace("/usr/lib/libssl.so.3", alternate), expected)


def test_verify_expat_version_accepts_reviewed_minimum() -> None:
    verify_expat_version((2, 8, 1))


def test_verify_expat_version_rejects_older_runtime() -> None:
    with pytest.raises(SystemExit, match=r"Expat 2\.8\.1 or newer is required"):
        verify_expat_version((2, 7, 1))


@pytest.mark.parametrize("package", ["nltk", "safety"])
def test_production_check_rejects_development_scanner_packages(
    monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    monkeypatch.setattr(runtime, "find_spec", lambda name: object() if name == package else None)
    with pytest.raises(SystemExit, match=package):
        runtime.main()


def test_production_check_accepts_runtime_without_scanner(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = []
    monkeypatch.setattr(runtime, "find_spec", lambda name: None)
    monkeypatch.setattr(pyexpat, "version_info", runtime.MINIMUM_EXPAT_VERSION)
    monkeypatch.setattr(runtime, "verify_runtime_hardening", lambda: checks.append("hardening"))
    monkeypatch.setattr(runtime, "verify_openssl_runtime", lambda: checks.append("openssl"))
    monkeypatch.setattr(PIL, "__version__", "13.0.0")
    runtime.main()
    assert checks == ["hardening", "openssl"]


def test_production_check_rejects_loaded_pillow_below_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime, "find_spec", lambda name: None)
    monkeypatch.setattr(pyexpat, "version_info", runtime.MINIMUM_EXPAT_VERSION)
    monkeypatch.setattr(runtime, "verify_runtime_hardening", lambda: None)
    monkeypatch.setattr(runtime, "verify_openssl_runtime", lambda: None)
    monkeypatch.setattr(PIL, "__version__", "12.3.0")
    with pytest.raises(SystemExit, match=r"Pillow 13\.0"):
        runtime.main()
