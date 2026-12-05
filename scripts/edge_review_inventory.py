"""Validate and fingerprint a Grype report for human review of one edge image.

The caller must establish custody of the raw scan and official CISA catalog, and
verify index-to-child membership independently. This helper never approves a release.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypedDict

REPOSITORY = "ghcr.io/pullboxapp/pullbox"
GRYPE_VERSION = "0.110.0"
ARCHITECTURES = ("amd64", "arm64")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
IMAGE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CVE_ID = re.compile(r"CVE-[0-9]{4}-[0-9]{4,19}")
RFC3339 = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
SEVERITIES = frozenset({"Critical", "High", "Medium", "Low", "Negligible", "Unknown"})

type InventoryRow = tuple[str, str, str, str, str, str, tuple[str, ...]]


class InventoryReceipt(TypedDict):
    """Machine-readable receipt; only the complete inventory enters the fingerprint."""

    sha: str
    arch: str
    child_digest: str
    index_digest: str | None
    scan_timestamp: str
    db_built: str
    kev_catalog_version: str
    kev_date_released: str
    inventory: list[InventoryRow]
    inventory_sha256: str


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{field} must be an object")
    return value


def _array(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.isprintable() or value != value.strip():
        raise ValueError(f"{field} must be a nonempty printable string")
    return value


def _fresh_date(value: object, field: str, now: datetime, max_age: timedelta) -> datetime:
    timestamp = _string(value, field)
    if not RFC3339.fullmatch(timestamp):
        raise ValueError(f"{field} must be an RFC 3339 timestamp")
    try:
        parsed = datetime.fromisoformat(timestamp).astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise ValueError(f"{field} is not a valid timestamp") from error
    if not timedelta() <= now - parsed <= max_age:
        raise ValueError(f"{field} is stale or in the future")
    return parsed


def _verify_image(
    report: dict[str, object], *, sha: str, arch: str, child_digest: str, index_digest: str | None
) -> None:
    if not COMMIT_SHA.fullmatch(sha) or arch not in ARCHITECTURES:
        raise ValueError("expected image identity requires an exact commit SHA and architecture")
    if not IMAGE_DIGEST.fullmatch(child_digest) or (
        index_digest is not None and not IMAGE_DIGEST.fullmatch(index_digest)
    ):
        raise ValueError("expected image identity requires exact SHA-256 digests")
    source = _object(report.get("source"), "image source")
    target = _object(source.get("target"), "image target")
    labels = _object(target.get("labels"), "image labels")
    if (
        source.get("type") != "image"
        or target.get("os") != "linux"
        or target.get("architecture") != arch
        or target.get("manifestDigest") != child_digest
        or labels.get("org.opencontainers.image.revision") != sha
    ):
        raise ValueError("Grype image report does not match the expected commit and platform")
    accepted_refs = [f"{REPOSITORY}@{child_digest}"]
    if index_digest is not None:
        accepted_refs.append(f"{REPOSITORY}@{index_digest}")
    reference = target.get("userInput")
    if reference not in accepted_refs:
        raise ValueError("Grype did not scan the expected immutable Pullbox image reference")
    if reference not in _array(target.get("repoDigests"), "image repository digests"):
        raise ValueError("Grype image repository digests do not contain the scanned reference")


def _verify_scanner(report: dict[str, object], now: datetime) -> tuple[datetime, datetime]:
    descriptor = _object(report.get("descriptor"), "Grype descriptor")
    if descriptor.get("name") != "grype" or descriptor.get("version") != GRYPE_VERSION:
        raise ValueError(f"scan must come from pinned Grype {GRYPE_VERSION}")
    config = _object(descriptor.get("configuration"), "Grype configuration")
    if (
        config.get("only-fixed") is not False
        or config.get("only-notfixed") is not False
        or config.get("ignore-wontfix") != ""
        or config.get("exclude") != []
        or config.get("vex-documents") != []
    ):
        raise ValueError("filtered Grype report cannot substantiate the complete inventory")
    scanned = _fresh_date(
        descriptor.get("timestamp"), "Grype scan timestamp", now, timedelta(hours=24)
    )
    db = _object(descriptor.get("db"), "Grype database")
    status = _object(db.get("status"), "Grype database status")
    if status.get("valid") is not True:
        raise ValueError("scan does not have a valid Grype database")
    built = _fresh_date(
        status.get("built"), "Grype database built timestamp", now, timedelta(hours=48)
    )
    if built > scanned:
        raise ValueError("Grype database is newer than the scan")
    return scanned, built


def _read_kev(kev: object, now: datetime) -> tuple[set[str], str, datetime]:
    catalog = _object(kev, "CISA KEV catalog")
    version = _string(catalog.get("catalogVersion"), "CISA KEV catalog version")
    released = _fresh_date(catalog.get("dateReleased"), "CISA KEV release", now, timedelta(days=7))
    rows = _array(catalog.get("vulnerabilities"), "CISA KEV vulnerabilities")
    count = catalog.get("count")
    if type(count) is not int or count <= 0 or count != len(rows):
        raise ValueError("CISA KEV count must match a nonempty catalog")
    ids: set[str] = set()
    for row in rows:
        cve = _string(_object(row, "CISA KEV entry").get("cveID"), "CISA KEV CVE")
        if not CVE_ID.fullmatch(cve):
            raise ValueError("invalid CISA KEV CVE identifier")
        if cve in ids:
            raise ValueError("duplicate KEV CVE identifier")
        ids.add(cve)
    return ids, version, released


def _review_finding(match: object, exploited: set[str]) -> InventoryRow | None:
    row = _object(match, "Grype match")
    vulnerability = _object(row.get("vulnerability"), "Grype vulnerability")
    severity = _string(vulnerability.get("severity"), "Grype severity")
    if severity not in SEVERITIES:
        raise ValueError("unrecognized Grype severity")
    if severity == "Critical":
        raise ValueError("Critical finding cannot go through edge review")
    identifier = _string(vulnerability.get("id"), "vulnerability identifier")
    aliases = {identifier}
    for related in _array(row.get("relatedVulnerabilities", []), "related vulnerabilities"):
        alias = _string(
            _object(related, "related vulnerability").get("id"), "related vulnerability identifier"
        )
        aliases.add(alias)
    if aliases & exploited:
        raise ValueError(f"Finding {identifier} matches the CISA KEV catalog")
    if severity != "High":
        return None

    if not CVE_ID.fullmatch(identifier):
        raise ValueError("High finding must have a valid primary CVE identifier")
    artifact = _object(row.get("artifact"), "High artifact")
    fix = _object(vulnerability.get("fix"), "High fix")
    fix_state = _string(fix.get("state"), "High fix state")
    versions = tuple(
        sorted(
            _string(version, "High fix version")
            for version in _array(fix.get("versions"), "High fix versions")
        )
    )
    if fix_state not in {"not-fixed", "wont-fix"} or versions:
        raise ValueError(f"High finding {identifier} has a fix or lacks a verified unfixable state")
    for details in _array(row.get("matchDetails"), "High match details"):
        match_details = _object(details, "High match detail")
        if "fix" in match_details:
            raise ValueError(f"High finding {identifier} has a match-specific fix")
    return (
        identifier,
        _string(artifact.get("type"), "High artifact type"),
        _string(artifact.get("name"), "High artifact name"),
        _string(artifact.get("version"), "High artifact version"),
        severity,
        fix_state,
        versions,
    )


def validate_inventory(
    scan: object,
    kev: object,
    *,
    sha: str,
    arch: str,
    child_digest: str,
    now: datetime,
    index_digest: str | None = None,
) -> InventoryReceipt:
    """Return an exact inventory of all reviewed High findings or fail closed."""
    if now.utcoffset() is None:
        raise ValueError("review time must have a UTC offset")
    report = _object(scan, "Grype report")
    _verify_image(report, sha=sha, arch=arch, child_digest=child_digest, index_digest=index_digest)
    scanned, built = _verify_scanner(report, now)
    exploited, kev_version, kev_released = _read_kev(kev, now)
    matches = _array(report.get("matches"), "Grype matches")
    # The pinned Grype JSON format omits ignoredMatches when there are none.
    ignored = _array(report.get("ignoredMatches", []), "Grype ignoredMatches")
    findings: set[InventoryRow] = set()
    for match in (*matches, *ignored):
        row = _review_finding(match, exploited)
        if row is not None:
            findings.add(row)
    inventory = sorted(findings)
    canonical = json.dumps(inventory, ensure_ascii=False, separators=(",", ":")) + "\n"
    return {
        "sha": sha,
        "arch": arch,
        "child_digest": child_digest,
        "index_digest": index_digest,
        "scan_timestamp": scanned.isoformat(),
        "db_built": built.isoformat(),
        "kev_catalog_version": kev_version,
        "kev_date_released": kev_released.isoformat(),
        "inventory": inventory,
        "inventory_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON object key in edge review evidence")
    return fields


def _reject_constant(_constant: str) -> None:
    raise ValueError("invalid JSON constant in edge review evidence")


def _read_json(path: Path) -> object:
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", type=Path, required=True)
    parser.add_argument("--kev", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--arch", required=True, choices=ARCHITECTURES)
    parser.add_argument("--child-digest", required=True)
    parser.add_argument("--index-digest")
    args = parser.parse_args(argv)
    try:
        receipt = validate_inventory(
            _read_json(args.scan),
            _read_json(args.kev),
            sha=args.sha,
            arch=args.arch,
            child_digest=args.child_digest,
            index_digest=args.index_digest,
            now=datetime.now(UTC),
        )
    except (OSError, ValueError) as error:
        parser.exit(1, f"Edge review evidence rejected: {error}\n")
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
