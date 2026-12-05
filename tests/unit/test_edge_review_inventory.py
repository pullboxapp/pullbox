"""An edge review only accepts complete, fresh evidence for the requested image."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import edge_review_inventory as review

NOW = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
SHA = "a" * 40
CHILD = "sha256:" + "b" * 64
INDEX = "sha256:" + "c" * 64
REPOSITORY = "ghcr.io/pullboxapp/pullbox"
CVE = "CVE-2026-12345"
KEV_CVE = "CVE-2026-54321"


def _finding(cve: str = CVE) -> dict[str, Any]:
    return {
        "artifact": {"type": "deb", "name": "libexample", "version": "1.0-1+dhi1"},
        "matchDetails": [{"type": "exact-direct-match"}],
        "relatedVulnerabilities": [],
        "vulnerability": {
            "id": cve,
            "severity": "High",
            "fix": {"state": "not-fixed", "versions": []},
        },
    }


@pytest.fixture
def scan() -> dict[str, Any]:
    return {
        "source": {
            "type": "image",
            "target": {
                "userInput": f"{REPOSITORY}@{CHILD}",
                "manifestDigest": CHILD,
                "architecture": "amd64",
                "os": "linux",
                "labels": {"org.opencontainers.image.revision": SHA},
                "repoDigests": [f"{REPOSITORY}@{CHILD}"],
            },
        },
        "descriptor": {
            "name": "grype",
            "version": "0.110.0",
            "timestamp": (NOW - timedelta(hours=1)).isoformat(),
            "db": {"status": {"valid": True, "built": (NOW - timedelta(hours=6)).isoformat()}},
            "configuration": {
                "exclude": [],
                "ignore-wontfix": "",
                "only-fixed": False,
                "only-notfixed": False,
                "vex-documents": [],
            },
        },
        "matches": [_finding()],
    }


@pytest.fixture
def kev() -> dict[str, Any]:
    return {
        "catalogVersion": "2026.12.05",
        "dateReleased": NOW.isoformat(),
        "count": 1,
        "vulnerabilities": [{"cveID": KEV_CVE}],
    }


def _validate(
    scan: dict[str, Any], kev: dict[str, Any], *, index_digest: str | None = None
) -> review.InventoryReceipt:
    return review.validate_inventory(
        scan,
        kev,
        sha=SHA,
        arch="amd64",
        child_digest=CHILD,
        index_digest=index_digest,
        now=NOW,
    )


def test_canonical_union_preserves_inherited_fingerprint_contract(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    earlier = _finding("CVE-2025-9999")
    earlier["vulnerability"]["fix"]["state"] = "wont-fix"
    scan["ignoredMatches"] = [_finding(), earlier]
    canonical = (
        b'[["CVE-2025-9999","deb","libexample","1.0-1+dhi1","High","wont-fix",[]],'
        b'["CVE-2026-12345","deb","libexample","1.0-1+dhi1","High","not-fixed",[]]]\n'
    )

    receipt = _validate(scan, kev)

    assert json.loads(json.dumps(receipt["inventory"])) == json.loads(canonical)
    assert receipt["inventory_sha256"] == hashlib.sha256(canonical).hexdigest()
    assert receipt["child_digest"] == CHILD
    assert receipt["sha"] == SHA
    assert receipt["arch"] == "amd64"


def test_supports_grype_omitting_empty_ignored_matches(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    scan["matches"] = []
    assert _validate(scan, kev)["inventory"] == []


def test_rejects_critical_even_under_an_ignore_rule(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    critical = _finding()
    critical["vulnerability"]["severity"] = "Critical"
    scan["ignoredMatches"] = [critical]
    with pytest.raises(ValueError, match="Critical"):
        _validate(scan, kev)


def test_rejects_known_exploited_even_below_high(scan: dict[str, Any], kev: dict[str, Any]) -> None:
    finding = _finding(KEV_CVE)
    finding["vulnerability"]["severity"] = "Medium"
    scan["matches"].append(finding)
    with pytest.raises(ValueError, match="CISA KEV"):
        _validate(scan, kev)


@pytest.mark.parametrize(
    "state, versions", [("fixed", []), ("not-fixed", ["1.1"]), ("unknown", [])]
)
def test_rejects_high_with_fix_or_uncertain_fix_state(
    scan: dict[str, Any], kev: dict[str, Any], state: str, versions: list[str]
) -> None:
    scan["matches"][0]["vulnerability"]["fix"] = {"state": state, "versions": versions}
    with pytest.raises(ValueError, match=r"High.*fix"):
        _validate(scan, kev)


def test_rejects_high_with_match_specific_suggested_fix(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    scan["matches"][0]["matchDetails"][0]["fix"] = {"suggestedVersion": "1.1"}
    with pytest.raises(ValueError, match=r"High.*fix"):
        _validate(scan, kev)


@pytest.mark.parametrize("related", [False, True])
def test_rejects_kev_high_including_alias_and_ignored_matches(
    scan: dict[str, Any], kev: dict[str, Any], related: bool
) -> None:
    finding = _finding(CVE if related else KEV_CVE)
    if related:
        finding["relatedVulnerabilities"] = [{"id": KEV_CVE}]
    scan["ignoredMatches"] = [finding]
    with pytest.raises(ValueError, match="KEV"):
        _validate(scan, kev)


@pytest.mark.parametrize("user_input", [f"{REPOSITORY}:edge", f"example.com/image@{CHILD}"])
def test_rejects_mutable_or_unrelated_scan_input(
    scan: dict[str, Any], kev: dict[str, Any], user_input: str
) -> None:
    scan["source"]["target"]["userInput"] = user_input
    with pytest.raises(ValueError, match="immutable Pullbox image"):
        _validate(scan, kev)


@pytest.mark.parametrize(
    "field, value",
    [
        ("architecture", "arm64"),
        ("os", "windows"),
        ("manifestDigest", INDEX),
        ("labels", {"org.opencontainers.image.revision": "d" * 40}),
        ("repoDigests", [f"{REPOSITORY}@{INDEX}"]),
    ],
)
def test_rejects_incorrect_image_identity(
    scan: dict[str, Any], kev: dict[str, Any], field: str, value: object
) -> None:
    scan["source"]["target"][field] = value
    with pytest.raises(ValueError, match="image"):
        _validate(scan, kev)


def test_requires_explicit_index_when_scan_requested_immutable_index(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    scan["source"]["target"].update(
        userInput=f"{REPOSITORY}@{INDEX}", repoDigests=[f"{REPOSITORY}@{INDEX}"]
    )
    with pytest.raises(ValueError, match="immutable Pullbox image"):
        _validate(scan, kev)
    assert _validate(scan, kev, index_digest=INDEX)["index_digest"] == INDEX


@pytest.mark.parametrize(
    "path, value, message",
    [
        (("descriptor", "version"), "0.109.0", "pinned Grype"),
        (("descriptor", "timestamp"), "", "scan timestamp"),
        (("descriptor", "timestamp"), "2026-12-05T22:00:00+00:60", "scan timestamp"),
        (("descriptor", "timestamp"), (NOW - timedelta(hours=25)).isoformat(), "scan timestamp"),
        (("descriptor", "timestamp"), (NOW + timedelta(seconds=1)).isoformat(), "scan timestamp"),
        (("descriptor", "db", "status", "valid"), False, "valid Grype database"),
        (("descriptor", "db", "status", "built"), (NOW - timedelta(hours=49)).isoformat(), "built"),
        (("descriptor", "db", "status", "built"), NOW.isoformat(), "newer than the scan"),
        (("descriptor", "configuration", "only-fixed"), True, "filtered"),
        (("descriptor", "configuration", "exclude"), ["/usr"], "filtered"),
        (("descriptor", "configuration", "ignore-wontfix"), "all", "filtered"),
        (("matches",), None, "matches"),
        (("ignoredMatches",), {}, "ignoredMatches"),
    ],
)
def test_rejects_malformed_incomplete_or_stale_scan(
    scan: dict[str, Any], kev: dict[str, Any], path: tuple[str, ...], value: object, message: str
) -> None:
    target = scan
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    with pytest.raises(ValueError, match=message):
        _validate(scan, kev)


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("dateReleased", (NOW - timedelta(days=8)).isoformat(), "KEV release"),
        ("dateReleased", NOW.replace(tzinfo=None).isoformat(), "KEV release"),
        ("count", True, "KEV count"),
        ("count", 0, "KEV count"),
        ("vulnerabilities", [{"cveID": "not-a-cve"}], "KEV CVE"),
    ],
)
def test_rejects_incomplete_or_stale_kev_catalog(
    scan: dict[str, Any], kev: dict[str, Any], field: str, value: object, message: str
) -> None:
    kev[field] = value
    with pytest.raises(ValueError, match=message):
        _validate(scan, kev)


def test_rejects_duplicate_kev_ids_even_when_count_matches(
    scan: dict[str, Any], kev: dict[str, Any]
) -> None:
    kev["vulnerabilities"] *= 2
    kev["count"] = 2
    with pytest.raises(ValueError, match="duplicate KEV"):
        _validate(scan, kev)


@pytest.mark.parametrize(
    "scan_payload, error",
    [
        ('{"matches": [], "matches": []}', "duplicate JSON object key"),
        ('{"matches": [], "unexpected": NaN}', "invalid JSON constant"),
    ],
)
def test_cli_rejects_invalid_json_without_printing_a_receipt(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scan_payload: str,
    error: str,
) -> None:
    report_path = tmp_path / "scan.json"
    report_path.write_text(scan_payload, encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        review.main(
            [
                "--scan",
                str(report_path),
                "--kev",
                str(tmp_path / "kev.json"),
                "--sha",
                SHA,
                "--arch",
                "amd64",
                "--child-digest",
                CHILD,
            ]
        )

    assert exit_info.value.code == 1
    stdout, stderr = capsys.readouterr()
    assert not stdout
    assert error in stderr
