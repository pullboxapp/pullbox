"""Stage authenticated, installed OpenSSL packages without copying the dev image."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path, PurePosixPath

VERSION = "3.5.10-1~deb13u1"
PACKAGES = ("libssl3t64", "openssl", "openssl-provider-legacy")


def status_records(text: str) -> dict[str, str]:
    """Preserve original dpkg paragraphs, rejecting ambiguous package identities."""
    records: dict[str, str] = {}
    for paragraph in text.strip().split("\n\n"):
        if not paragraph.strip():
            continue
        name = fields(paragraph).get("Package", "")
        if not name or name in records:
            raise ValueError("Missing or duplicate dpkg package identity")
        records[name] = paragraph
    return records


def fields(paragraph: str) -> dict[str, str]:
    return {
        line.split(": ", 1)[0]: line.split(": ", 1)[1]
        for line in paragraph.splitlines()
        if line and not line[0].isspace() and ": " in line
    }


def member(root: Path, path: str) -> Path:
    """Package paths may not escape either root through traversal or parent links."""
    value = PurePosixPath(path)
    if not value.is_absolute() or ".." in value.parts:
        raise ValueError(f"Unsafe package path: {path}")
    target = root / str(value).lstrip("/")
    if target != root and not target.parent.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Package parent escapes root: {path}")
    return target


def stage(source: Path, base_status: Path, output: Path) -> None:
    """Copy only selected package payloads and their truthful installed records."""
    source = source.resolve()
    original = status_records(base_status.read_text())
    installed = status_records((source / "var/lib/dpkg/status").read_text())
    architecture = fields(original["libssl3t64"])["Architecture"]
    if architecture not in {"amd64", "arm64"}:
        raise ValueError("Unsupported runtime architecture")
    output.mkdir(parents=True, exist_ok=True)
    if output.is_symlink() or any(output.iterdir()):
        raise ValueError("Security overlay output must be an empty directory")
    files: dict[str, str] = {}
    links: dict[str, str] = {}
    info = source / "var/lib/dpkg/info"
    for name in PACKAGES:
        record = installed[name]
        values = fields(record)
        if (
            values.get("Version") != VERSION
            or values.get("Status") != "install ok installed"
            or values.get("Architecture") != architecture
            or fields(original[name]).get("Architecture") != architecture
        ):
            raise ValueError(f"Unreviewed OpenSSL version, state or architecture: {name}")
        stem = (
            name + ":" + architecture if (info / f"{name}:{architecture}.list").is_file() else name
        )
        listing = info / f"{stem}.list"
        sums = info / f"{stem}.md5sums"
        base_info = base_status.parent / "info"
        base_stem = (
            name + ":" + architecture
            if (base_info / f"{name}:{architecture}.list").is_file()
            else name
        )
        old_members = {
            str(PurePosixPath(path))
            for path in (base_info / f"{base_stem}.list").read_text().splitlines()
        }
        new_members = {str(PurePosixPath(path)) for path in listing.read_text().splitlines()}
        if not old_members <= new_members:
            raise ValueError(f"Overlay would leave obsolete base package files: {name}")
        # These hashes come from the packages installed by authenticated apt.
        # Refuse to re-label files changed after installation as the fixed version.
        checksums: dict[str, str] = {}
        for line in sums.read_text().splitlines():
            checksum, relative = line.split(maxsplit=1)
            checksums["/" + relative.lstrip("/")] = checksum
        conffiles = False
        for line in record.splitlines():
            if line == "Conffiles:":
                conffiles = True
            elif conffiles and line.startswith(" "):
                path, checksum, *_flags = line.split()
                checksums[path] = checksum
            else:
                conffiles = False
        for path, checksum in checksums.items():
            payload = member(source, path)
            if hashlib.md5(payload.read_bytes(), usedforsecurity=False).hexdigest() != checksum:
                raise ValueError(f"Installed package checksum mismatch: {path}")
        for path in listing.read_text().splitlines():
            src, dest = member(source, path), member(output, path)
            if src == source:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                target = os.readlink(src)
                if dest.exists() or dest.is_symlink():
                    dest.unlink()
                dest.symlink_to(target)
                links[path] = target
            elif src.is_dir():
                dest.mkdir(exist_ok=True)
                shutil.copystat(src, dest)
            elif src.is_file():
                if path not in checksums:
                    raise ValueError(f"Installed package file has no checksum: {path}")
                shutil.copy2(src, dest)
                files[path] = hashlib.sha256(src.read_bytes()).hexdigest()
            else:
                raise ValueError(f"Missing or special installed package file: {path}")
        target_info = output / "var/lib/dpkg/info"
        target_info.mkdir(parents=True, exist_ok=True)
        for metadata in info.glob(stem + ".*"):
            if not metadata.is_file() or metadata.is_symlink():
                raise ValueError("Invalid dpkg package metadata")
            shutil.copy2(metadata, target_info / metadata.name)
            # DHI also records this package under its unqualified name. Keep
            # both metadata spellings current rather than leaving stale inputs.
            suffix = metadata.name.removeprefix(stem)
            if metadata.name != name + suffix:
                shutil.copy2(metadata, target_info / (name + suffix))
        for metadata in target_info.glob(name + ".*"):
            path = "/var/lib/dpkg/info/" + metadata.name
            files[path] = hashlib.sha256(metadata.read_bytes()).hexdigest()
        for metadata in target_info.glob(stem + ".*"):
            path = "/var/lib/dpkg/info/" + metadata.name
            files[path] = hashlib.sha256(metadata.read_bytes()).hexdigest()
        # Syft/Grype reads both Debian's aggregate status and DHI's split
        # records. Update both from the same successfully installed package.
        split_status = output / "var/lib/dpkg/status.d" / name
        split_status.parent.mkdir(parents=True, exist_ok=True)
        split_status.write_text(record + "\n")
        files["/var/lib/dpkg/status.d/" + name] = hashlib.sha256(
            split_status.read_bytes()
        ).hexdigest()
        original[name] = record
    triplet = "aarch64-linux-gnu" if architecture == "arm64" else "x86_64-linux-gnu"
    required = {
        "/usr/bin/openssl",
        f"/usr/lib/{triplet}/libssl.so.3",
        f"/usr/lib/{triplet}/libcrypto.so.3",
        f"/usr/lib/{triplet}/ossl-modules/legacy.so",
    }
    if not required <= files.keys():
        raise ValueError("Incomplete OpenSSL runtime payload")
    status = output / "var/lib/dpkg/status"
    status.write_text("\n\n".join(original.values()) + "\n\n")
    files["/var/lib/dpkg/status"] = hashlib.sha256(status.read_bytes()).hexdigest()
    manifest = output / "usr/share/pullbox/runtime-openssl.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                "version": VERSION,
                "architecture": architecture,
                "packages": list(PACKAGES),
                "files": files,
                "links": links,
            },
            sort_keys=True,
        )
        + "\n"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("/"))
    parser.add_argument("--base-status", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    stage(args.source, args.base_status, args.output)
