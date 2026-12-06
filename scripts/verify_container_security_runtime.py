"""Verify security-sensitive libraries embedded in the production runtime."""

from __future__ import annotations

import hashlib
import json
import os
import pyexpat
import re
import shutil
import ssl
from importlib.util import find_spec
from pathlib import Path, PurePosixPath

import PIL

MINIMUM_EXPAT_VERSION = (2, 8, 1)
MINIMUM_OPENSSL_VERSION = (3, 5, 10)
MINIMUM_PILLOW_VERSION = (13, 0, 0)
OPENSSL_PACKAGE_VERSION = "3.5.10-1~deb13u1"
OPENSSL_PACKAGES = ("libssl3t64", "openssl", "openssl-provider-legacy")
OPENSSL_TRIPLETS = {"amd64": "x86_64-linux-gnu", "arm64": "aarch64-linux-gnu"}
OPENSSL_LIBRARY_NAMES = frozenset({"libssl.so.3", "libcrypto.so.3"})


def verify_runtime_hardening() -> None:
    """Reject privileged runtimes and development tools in the final image."""
    if (os.geteuid(), os.getegid()) != (65532, 65532):
        raise SystemExit("Container must run as UID/GID 65532:65532")
    for tool in ("sh", "bash", "apt", "apt-get", "dpkg", "curl", "gcc", "g++"):
        if shutil.which(tool) is not None:
            raise SystemExit(f"Builder tool must not ship in the runtime: {tool}")


def verify_openssl_version(version: str) -> None:
    """Check the OpenSSL library loaded by Python, not just its package inventory."""
    # OPENSSL_VERSION_INFO uses the older fix/patch layout even with OpenSSL 3.
    match = re.match(r"^OpenSSL ([0-9]+)\.([0-9]+)\.([0-9]+)(?:\s|$)", version)
    if match is None or tuple(int(part) for part in match.groups()) < MINIMUM_OPENSSL_VERSION:
        raise SystemExit(f"OpenSSL 3.5.10 or newer is required; found {version}")


def verify_pillow_version(version: str) -> None:
    """Require a stable Pillow release with the reviewed image decoder fixes."""
    match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:\.post[0-9]+)?", version)
    if match is None or tuple(int(part) for part in match.groups()) < MINIMUM_PILLOW_VERSION:
        raise SystemExit(f"Stable Pillow 13.0 or newer is required; found {version}")


def _overlay_path(root: Path, path: str) -> Path:
    member = PurePosixPath(path)
    if not member.is_absolute() or ".." in member.parts or str(member) != path:
        raise SystemExit("Invalid path in OpenSSL overlay manifest")
    target = root / path.lstrip("/")
    if target == root or not target.parent.resolve().is_relative_to(root.resolve()):
        raise SystemExit("OpenSSL overlay path escapes the runtime root")
    return target


def _manifest_mapping(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or any(
        not isinstance(path, str) or not isinstance(item, str) for path, item in value.items()
    ):
        raise SystemExit("Invalid file inventory in OpenSSL overlay manifest")
    return value


def _verify_openssl_inventory(root: Path, architecture: str) -> None:
    status = (root / "var/lib/dpkg/status").read_text(encoding="utf-8")
    for package in OPENSSL_PACKAGES:
        record = (root / f"var/lib/dpkg/status.d/{package}").read_text(encoding="utf-8").strip()
        fields = {
            "Package": package,
            "Version": OPENSSL_PACKAGE_VERSION,
            "Architecture": architecture,
            "Status": "install ok installed",
        }
        if any(
            [line for line in record.splitlines() if line.startswith(f"{key}:")]
            != [f"{key}: {value}"]
            for key, value in fields.items()
        ):
            raise SystemExit(f"Unexpected installed OpenSSL package: {package}")
        matches = [
            paragraph.strip()
            for paragraph in status.split("\n\n")
            if f"Package: {package}" in paragraph.splitlines()
        ]
        if matches != [record]:
            raise SystemExit(f"Inconsistent installed OpenSSL package inventory: {package}")


def verify_openssl_files(root: Path = Path("/")) -> set[str]:
    """Require verified package inventory and payload; return reviewed library paths."""
    manifest_path = _overlay_path(root, "/usr/share/pullbox/runtime-openssl.json")
    try:
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise SystemExit("OpenSSL overlay manifest must be a regular file")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit("OpenSSL overlay manifest is missing or unreadable") from error
    if not isinstance(manifest, dict) or manifest.get("version") != OPENSSL_PACKAGE_VERSION:
        raise SystemExit("Unexpected OpenSSL security overlay version")
    packages = manifest.get("packages")
    if (
        not isinstance(packages, list)
        or not all(isinstance(package, str) for package in packages)
        or sorted(packages) != sorted(OPENSSL_PACKAGES)
    ):
        raise SystemExit("Unexpected OpenSSL security overlay packages")
    architecture = manifest.get("architecture")
    if not isinstance(architecture, str) or architecture not in OPENSSL_TRIPLETS:
        raise SystemExit("Unexpected OpenSSL overlay architecture")
    library_dir = f"/usr/lib/{OPENSSL_TRIPLETS[architecture]}"
    libraries = {f"{library_dir}/{name}" for name in OPENSSL_LIBRARY_NAMES}
    files = _manifest_mapping(manifest.get("files"))
    links = _manifest_mapping(manifest.get("links"))
    required = libraries | {
        "/usr/bin/openssl",
        f"{library_dir}/ossl-modules/legacy.so",
        "/var/lib/dpkg/status",
        *(f"/var/lib/dpkg/status.d/{name}" for name in OPENSSL_PACKAGES),
    }
    if not required <= files.keys() or files.keys() & links.keys():
        raise SystemExit("Incomplete or conflicting OpenSSL payload or package inventory")
    for path, expected in files.items():
        file = _overlay_path(root, path)
        if (
            file.is_symlink()
            or not file.is_file()
            or hashlib.sha256(file.read_bytes()).hexdigest() != expected
        ):
            raise SystemExit(f"OpenSSL payload or inventory changed: {path}")
    for path, target in links.items():
        file = _overlay_path(root, path)
        if not file.is_symlink() or str(file.readlink()) != target:
            raise SystemExit(f"OpenSSL package link changed: {path}")
    _verify_openssl_inventory(root, architecture)
    return libraries


def verify_loaded_openssl(maps: str, expected: set[str]) -> None:
    """Require the exact two reviewed libraries and reject deleted or alternate copies."""
    loaded: set[str] = set()
    for line in maps.splitlines():
        parts = line.split(maxsplit=5)
        if len(parts) == 6:
            path = parts[5]
            if PurePosixPath(path.removesuffix(" (deleted)")).name in OPENSSL_LIBRARY_NAMES:
                loaded.add(path)
    if loaded != expected:
        raise SystemExit("Python loaded an unreviewed copy of OpenSSL")


def verify_openssl_runtime() -> None:
    verify_openssl_version(ssl.OPENSSL_VERSION)
    libraries = verify_openssl_files()
    verify_loaded_openssl(Path("/proc/self/maps").read_text(encoding="utf-8"), libraries)
    print(
        f"Container OpenSSL payload, inventory and loaded libraries verified: {ssl.OPENSSL_VERSION}"
    )


def verify_expat_version(version: tuple[int, int, int]) -> None:
    """Reject runtimes whose Python XML parser lacks reviewed Expat fixes."""
    if version < MINIMUM_EXPAT_VERSION:
        actual = ".".join(str(part) for part in version)
        required = ".".join(str(part) for part in MINIMUM_EXPAT_VERSION)
        raise SystemExit(f"Expat {required} or newer is required; found {actual}")


def main() -> None:
    """Run all container runtime security assertions."""
    for package in ("safety", "nltk"):
        if find_spec(package) is not None:
            raise SystemExit(f"Development-only package {package} must not ship in production")
    verify_runtime_hardening()
    print("Container excludes development-only Safety/NLTK dependencies")
    verify_expat_version(pyexpat.version_info)
    print(f"Container Expat runtime verified: {pyexpat.EXPAT_VERSION}")
    verify_openssl_runtime()
    verify_pillow_version(PIL.__version__)
    print(f"Container Pillow runtime verified: {PIL.__version__}")


if __name__ == "__main__":
    main()
