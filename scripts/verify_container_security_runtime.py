"""Verify security-sensitive libraries embedded in the production runtime."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import pyexpat
import re
import shutil
import ssl
import tempfile
import zipfile
from importlib.util import find_spec
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image

from pullbox.core.xml_security import parse_untrusted_xml

MINIMUM_EXPAT_VERSION = (2, 8, 1)
MINIMUM_OPENSSL_VERSION = (3, 5, 10)


def verify_runtime_hardening() -> None:
    """The security overlay must not turn the minimal runtime into a dev image."""
    if (os.geteuid(), os.getegid()) != (65532, 65532):
        raise SystemExit("Container must run as UID/GID 65532:65532")
    for tool in ("sh", "bash", "apt", "apt-get", "dpkg", "curl", "gcc", "g++"):
        if shutil.which(tool) is not None:
            raise SystemExit(f"Builder tool must not ship in the runtime: {tool}")


def verify_openssl_version(version: str) -> None:
    """Check the loaded library, not only a package version in the inventory."""
    # OPENSSL_VERSION_INFO retains the historical fix/patch tuple layout;
    # OpenSSL 3.5.10 reports (3, 5, 0, 10, 0), not (3, 5, 10, ...).
    match = re.match(r"^OpenSSL (\d+)\.(\d+)\.(\d+)(?:\s|$)", version)
    if match is None or tuple(int(part) for part in match.groups()) < MINIMUM_OPENSSL_VERSION:
        raise SystemExit(f"OpenSSL 3.5.10 or newer is required; found {version}")


def verify_openssl_files(root: Path = Path("/")) -> set[str]:
    """Require the installed payload and inventory to match the staged patch."""
    manifest = json.loads((root / "usr/share/pullbox/runtime-openssl.json").read_text())
    if manifest["version"] != "3.5.10-1~deb13u1" or set(manifest["packages"]) != {
        "libssl3t64",
        "openssl",
        "openssl-provider-legacy",
    }:
        raise SystemExit("Unexpected OpenSSL security overlay")
    if manifest["architecture"] not in {"amd64", "arm64"}:
        raise SystemExit("Unexpected OpenSSL overlay architecture")
    triplet = "aarch64-linux-gnu" if manifest["architecture"] == "arm64" else "x86_64-linux-gnu"
    required = {
        "/usr/bin/openssl",
        f"/usr/lib/{triplet}/libssl.so.3",
        f"/usr/lib/{triplet}/libcrypto.so.3",
        f"/usr/lib/{triplet}/ossl-modules/legacy.so",
        "/var/lib/dpkg/status",
        "/var/lib/dpkg/status.d/libssl3t64",
        "/var/lib/dpkg/status.d/openssl",
        "/var/lib/dpkg/status.d/openssl-provider-legacy",
    }
    if not required <= manifest["files"].keys():
        raise SystemExit("Incomplete OpenSSL payload or package inventory")
    for path, expected in manifest["files"].items():
        file = root / path.lstrip("/")
        if file.is_symlink() or hashlib.sha256(file.read_bytes()).hexdigest() != expected:
            raise SystemExit(f"OpenSSL payload or inventory changed: {path}")
    for path, target in manifest["links"].items():
        file = root / path.lstrip("/")
        if not file.is_symlink() or str(file.readlink()) != target:
            raise SystemExit(f"OpenSSL package link changed: {path}")
    return set(manifest["files"])


def verify_openssl_runtime() -> None:
    verify_openssl_version(ssl.OPENSSL_VERSION)
    files = verify_openssl_files()
    loaded = {
        line.split()[-1]
        for line in Path("/proc/self/maps").read_text().splitlines()
        if "/libssl.so.3" in line or "/libcrypto.so.3" in line
    }
    if len(loaded) != 2 or not loaded <= files:
        raise SystemExit("Python loaded an unreviewed copy of OpenSSL")
    print(
        f"Container OpenSSL payload, inventory and loaded libraries verified: {ssl.OPENSSL_VERSION}"
    )


def verify_expat_version(version: tuple[int, int, int]) -> None:
    """Reject runtimes whose Python XML parser lacks reviewed Expat fixes."""
    if version < MINIMUM_EXPAT_VERSION:
        actual = ".".join(str(part) for part in version)
        required = ".".join(str(part) for part in MINIMUM_EXPAT_VERSION)
        raise SystemExit(f"Expat {required} or newer is required; found {actual}")


def verify_utf16_xml_boundary() -> None:
    """Require malformed UTF-16 to fail before it reaches Expat."""
    malformed = (
        b"\xff\xfe<\x00C\x00o\x00m\x00i\x00c\x00I\x00n\x00f\x00o\x00>\x00"
        b"\x00\xd8<\x00/\x00C\x00o\x00m\x00i\x00c\x00I\x00n\x00f\x00o\x00>\x00"
    )
    try:
        parse_untrusted_xml(malformed)
    except ElementTree.ParseError:
        return
    raise SystemExit("Container must reject malformed UTF-16 XML before Expat parsing")


def verify_paired_pdf_boundary() -> None:
    """Require real bounded Poppler rendering and private paired staging in the image."""
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.core.metroninfo import parse_metroninfo
    from pullbox.core.metroninfo_schema import validate_metroninfo_xml
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
    from pullbox.utilities.executors.archive_metadata_staging import (
        stage_cbz_metadata_interruptible,
    )

    series = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES,
        identities=(
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.SERIES, "42"),
        ),
        values=MetadataValues(title="Runtime fixture"),
    )
    issue = MetadataSnapshot(
        entity_kind=MetadataEntityKind.ISSUE,
        identities=(
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "7"),
        ),
        values=MetadataValues(issue_number_text="50-x"),
    )

    async def probe(directory: Path) -> None:
        source = directory / "fixture.pdf"
        with (
            Image.new("RGB", (72, 90), "red") as first,
            Image.new("RGB", (72, 90), "blue") as second,
        ):
            first.save(source, format="PDF", save_all=True, append_images=[second])
        original = source.read_bytes()
        async with stage_cbz_metadata_interruptible(
            source, directory, series, issue, max_uncompressed_bytes=2_000_000
        ) as staged:
            staged.check_unchanged()
            with zipfile.ZipFile(staged.path) as archive:
                assert archive.testzip() is None
                assert archive.namelist() == [
                    "page_0000.jpg",
                    "page_0001.jpg",
                    "ComicInfo.xml",
                    "MetronInfo.xml",
                ]
                ci = parse_untrusted_xml(archive.read("ComicInfo.xml"))
                mi_payload = archive.read("MetronInfo.xml")
                validate_metroninfo_xml(mi_payload)
                mi = parse_metroninfo(mi_payload)
                assert ci.findtext("Series") == mi.series == "Runtime fixture"
                assert ci.findtext("Number") == mi.number == "50-x"
                for name, channel in (("page_0000.jpg", 0), ("page_0001.jpg", 2)):
                    with Image.open(io.BytesIO(archive.read(name))) as page:
                        assert page.size == (200, 250)
                        pixel = page.getpixel((100, 100))
                        assert isinstance(pixel, tuple)
                        assert pixel[channel] > 200 and pixel[1] < 20
        assert source.read_bytes() == original
        assert list(directory.iterdir()) == [source]

    with tempfile.TemporaryDirectory(prefix="pullbox-pdf-probe-") as directory:
        asyncio.run(probe(Path(directory)))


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
    verify_utf16_xml_boundary()
    print("Container malformed UTF-16 XML guard verified")
    verify_paired_pdf_boundary()
    print("Container paired PDF staging and source-preservation boundary verified")


if __name__ == "__main__":
    main()
