"""Tests for container runtime security assertions."""

from __future__ import annotations

import pytest

from scripts import verify_container_security_runtime as runtime
from scripts.verify_container_security_runtime import verify_expat_version


@pytest.mark.parametrize("version", ["OpenSSL 3.5.9", "OpenSSL 3.4.10", "LibreSSL 4.0.0"])
def test_openssl_runtime_rejects_unpatched_library(version: str) -> None:
    check = getattr(runtime, "verify_openssl_version", None)
    assert callable(check), "The final loaded OpenSSL library needs a blocking version check"
    with pytest.raises(SystemExit, match=r"OpenSSL 3\.5\.10"):
        check(version)


@pytest.mark.parametrize("version", ["OpenSSL 3.5.10 3 Dec 2026", "OpenSSL 3.6.0"])
def test_openssl_runtime_accepts_patched_library(version: str) -> None:
    runtime.verify_openssl_version(version)


@pytest.mark.parametrize("tool", ["sh", "apt-get", "dpkg", "curl", None])
def test_runtime_hardening_rejects_builder_tools(
    monkeypatch: pytest.MonkeyPatch, tool: str | None
) -> None:
    import os
    import shutil

    check = getattr(runtime, "verify_runtime_hardening", None)
    assert callable(check), "A security overlay must preserve the hardened runtime"
    monkeypatch.setattr(os, "geteuid", lambda: 65532)
    monkeypatch.setattr(os, "getegid", lambda: 65532)
    monkeypatch.setattr(
        shutil, "which", lambda command: "/usr/bin/" + command if command == tool else None
    )
    if tool is None:
        check()
    else:
        with pytest.raises(SystemExit, match="tool"):
            check()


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
    monkeypatch.setattr(runtime, "verify_runtime_hardening", lambda: None)
    monkeypatch.setattr(runtime, "find_spec", lambda name: None)
    monkeypatch.setattr(runtime.pyexpat, "version_info", runtime.MINIMUM_EXPAT_VERSION)
    monkeypatch.setattr(runtime, "verify_paired_pdf_boundary", lambda: None, raising=False)
    monkeypatch.setattr(runtime, "verify_openssl_runtime", lambda: None)
    runtime.main()


def test_production_check_requires_real_paired_pdf_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    monkeypatch.setattr(runtime, "verify_runtime_hardening", lambda: None)
    monkeypatch.setattr(runtime, "verify_openssl_runtime", lambda: None)
    monkeypatch.setattr(runtime, "find_spec", lambda name: None)
    monkeypatch.setattr(runtime.pyexpat, "version_info", runtime.MINIMUM_EXPAT_VERSION)
    monkeypatch.setattr(
        runtime, "verify_paired_pdf_boundary", lambda: calls.append("PDF"), raising=False
    )
    runtime.main()
    assert calls == ["PDF"], (
        "Production image must exercise its actual PDF renderer and paired worker"
    )


def test_production_check_rejects_runtime_without_utf16_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime, "verify_runtime_hardening", lambda: None)
    monkeypatch.setattr(runtime, "verify_openssl_runtime", lambda: None)
    monkeypatch.setattr(runtime, "find_spec", lambda name: None)
    monkeypatch.setattr(runtime.pyexpat, "version_info", runtime.MINIMUM_EXPAT_VERSION)
    monkeypatch.setattr(runtime, "parse_untrusted_xml", lambda _payload: object(), raising=False)

    with pytest.raises(SystemExit, match="malformed UTF-16"):
        runtime.main()
