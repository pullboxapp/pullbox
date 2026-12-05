"""Exercise the edge scan wrapper without downloading anything or writing tags."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/scan_reviewed_edge.sh"
REPOSITORY = "ghcr.io/pullboxapp/pullbox"
INDEX = "sha256:" + "a" * 64
AMD64 = "sha256:" + "b" * 64
ARM64 = "sha256:" + "c" * 64
RUNTIME = "sha256:" + "d" * 64
BUILDER = "sha256:" + "e" * 64
FINGERPRINT = "f" * 64
REVISION = "1" * 40
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"


def _manifest(digest: str, arch: str, os_name: str = "linux") -> dict[str, object]:
    return {
        "digest": digest,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "platform": {"os": os_name, "architecture": arch},
    }


def _write_index(path: Path, manifests: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": manifests,
            }
        ),
        encoding="utf-8",
    )


def _executable(path: Path, source: str) -> None:
    path.write_text(source, encoding="utf-8")
    path.chmod(0o700)


@pytest.fixture
def scanner(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    if shutil.which("jq") is None:
        pytest.skip("the scan wrapper requires jq")
    tools = tmp_path / "tools"
    tools.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    docker = tmp_path / "docker"
    docker.mkdir()
    (docker / "Dockerfile").write_text(
        "FROM dhi.io/python:3.14-debian13-dev AS builder\n"
        "FROM dhi.io/python:3.14-debian13 AS runtime\n",
        encoding="utf-8",
    )
    (tmp_path / ".grype.yaml").write_text("ignore: []\n", encoding="utf-8")
    _write_index(
        tmp_path / "mock-index.json",
        [
            _manifest(AMD64, "amd64"),
            _manifest(ARM64, "arm64"),
            _manifest("sha256:" + "0" * 64, "unknown", "unknown")
            | {"annotations": {"vnd.docker.reference.type": "attestation-manifest"}},
        ],
    )
    _executable(
        tools / "docker",
        r"""#!/usr/bin/env bash
set -euo pipefail
printf 'docker %s\n' "$*" >> "$PB_SCAN_TRACE"
case "$4" in
  dhi.io/python:3.14-debian13)
    if grep -q '^grype registry:' "$PB_SCAN_TRACE"; then
      printf '%s\n' "${PB_SCAN_LATE_RUNTIME:-$PB_SCAN_LIVE_RUNTIME}"
    else
      printf '%s\n' "$PB_SCAN_LIVE_RUNTIME"
    fi
    ;;
  dhi.io/python:3.14-debian13-dev) printf '%s\n' "$PB_SCAN_LIVE_BUILDER" ;;
  --raw) [[ "$5" == "ghcr.io/pullboxapp/pullbox@$PB_SCAN_INDEX" ]]; cat mock-index.json ;;
  *) exit 99 ;;
esac
""",
    )
    _executable(
        tools / "curl",
        r"""#!/usr/bin/env bash
set -euo pipefail
printf 'curl %s\n' "$*" >> "$PB_SCAN_TRACE"
[[ ${PB_SCAN_KEV_ERROR:-0} == 0 ]] || exit 22
while [[ $# -gt 1 ]]; do
  if [[ "$1" == --output ]]; then
    printf '{"catalogVersion":"test"}\n' > "$2"
    shift 2
  else
    shift
  fi
done
[[ "$1" == 'https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json' ]]
""",
    )
    _executable(
        tools / "python3",
        r"""#!/usr/bin/env bash
set -euo pipefail
printf 'python3 %s\n' "$*" >> "$PB_SCAN_TRACE"
if [[ "$*" == '-m scripts.edge_review_authorization scope' ]]; then
  if grep -q '^grype registry:' "$PB_SCAN_TRACE"; then
    exit "${PB_SCAN_LATE_SCOPE_ERROR:-0}"
  fi
  exit "${PB_SCAN_SCOPE_ERROR:-0}"
fi
[[ "$1" == -m && "$2" == scripts.edge_review_inventory ]]
shift 2
while [[ $# -gt 0 ]]; do
  case "$1" in
    --scan) [[ -s "$2" ]]; scan="$2" ;;
    --kev) [[ -s "$2" ]] ;;
    --sha) [[ "$2" == "$GITHUB_SHA" ]] ;;
    --arch) arch="$2" ;;
    --child-digest) digest="$2" ;;
    *) exit 99 ;;
  esac
  shift 2
done
[[ "$scan" == */release-"$arch".json ]]
case "$arch" in
  amd64) [[ "$digest" == "$PB_SCAN_AMD64" ]] ;;
  arm64) [[ "$digest" == "$PB_SCAN_ARM64" ]] ;;
  *) exit 99 ;;
esac
[[ "${PB_SCAN_REJECT_ARCH:-}" != "$arch" ]] || exit 1
if [[ "${PB_SCAN_MISMATCH_ARCH:-}" == "$arch" ]]; then
  printf '{"inventory_sha256":"%064d"}\n' 0
else
  printf '{"inventory_sha256":"%s"}\n' "$REVIEWED_EDGE_INVENTORY"
fi
""",
    )
    _executable(
        tools / "mock-grype",
        r"""#!/usr/bin/env bash
set -euo pipefail
printf 'grype %s auto=%s timestamp=%s db=%s\n' \
  "$*" "$GRYPE_DB_AUTO_UPDATE" "$GRYPE_TIMESTAMP" "$GRYPE_DB_CACHE_DIR" >> "$PB_SCAN_TRACE"
if [[ "$1" == db ]]; then
  [[ "$2" == update && "$GRYPE_DB_AUTO_UPDATE" == true && ! -e "$GRYPE_DB_CACHE_DIR" ]]
  [[ "${PB_SCAN_DB_ERROR:-0}" == 0 ]] || exit 1
  mkdir -p "$GRYPE_DB_CACHE_DIR"
  exit 0
fi
[[ -d "$GRYPE_DB_CACHE_DIR" && "$GRYPE_DB_AUTO_UPDATE" == false ]]
printf '{"fresh":true}\n'
case "$1" in
  "registry:ghcr.io/pullboxapp/pullbox@$PB_SCAN_AMD64") exit "${PB_SCAN_AMD64_RESULT:-0}" ;;
  "registry:ghcr.io/pullboxapp/pullbox@$PB_SCAN_ARM64") exit "${PB_SCAN_ARM64_RESULT:-0}" ;;
  *) exit 99 ;;
esac
""",
    )
    _executable(
        scripts / "install_ci_tool.sh",
        r"""#!/usr/bin/env bash
set -euo pipefail
printf 'install %s\n' "$1" >> "$PB_SCAN_TRACE"
[[ "$1" == grype ]]
cp "$PB_SCAN_TOOL" "$2/grype"
""",
    )
    trace = tmp_path / "trace.log"
    trace.touch()
    return tmp_path, os.environ | {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "PB_SCAN_TRACE": str(trace),
        "PB_SCAN_TOOL": str(tools / "mock-grype"),
        "PB_SCAN_INDEX": INDEX,
        "PB_SCAN_AMD64": AMD64,
        "PB_SCAN_ARM64": ARM64,
        "PB_SCAN_LIVE_RUNTIME": RUNTIME,
        "PB_SCAN_LIVE_BUILDER": BUILDER,
        "GITHUB_SHA": REVISION,
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "REVIEWED_EDGE_RUNTIME_BASE": RUNTIME,
        "REVIEWED_EDGE_BUILDER_BASE": BUILDER,
        "REVIEWED_EDGE_INVENTORY": FINGERPRINT,
    }


def _run(
    scanner: tuple[Path, dict[str, str]], *, digest: str = INDEX, **env: str
) -> subprocess.CompletedProcess[str]:
    cwd, defaults = scanner
    return subprocess.run(
        ["bash", str(SCRIPT), digest, str(cwd / "edge evidence")],
        cwd=cwd,
        env=defaults | env,
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )


def _trace(root: Path) -> list[str]:
    return (root / "trace.log").read_text(encoding="utf-8").splitlines()


def test_scans_both_verified_immutable_children_with_one_fresh_database(
    scanner: tuple[Path, dict[str, str]],
) -> None:
    root, _ = scanner
    result = _run(scanner, PB_SCAN_AMD64_RESULT="2")
    assert result.returncode == 0, result.stderr
    trace = _trace(root)
    assert trace[0] == "python3 -m scripts.edge_review_authorization scope"
    assert trace[-3] == "python3 -m scripts.edge_review_authorization scope"
    inspect = "docker buildx imagetools inspect"
    format_arg = "--format {{.Manifest.Digest}}"
    base_checks = [
        f"{inspect} dhi.io/python:3.14-debian13 {format_arg}",
        f"{inspect} dhi.io/python:3.14-debian13-dev {format_arg}",
    ]
    assert [line for line in trace if line.startswith("docker ")] == [
        *base_checks,
        f"{inspect} --raw {REPOSITORY}@{INDEX}",
        *base_checks,
    ]
    assert trace.count("install grype") == 1
    [update, amd64, arm64] = [line for line in trace if line.startswith("grype ")]
    assert update.startswith("grype db update ") and "auto=true timestamp=true" in update
    for digest, scan in ((AMD64, amd64), (ARM64, arm64)):
        assert scan.startswith(f"grype registry:{REPOSITORY}@{digest} ")
        assert "--config .grype.yaml --fail-on high -o json" in scan
        assert "auto=false timestamp=true" in scan
        assert scan.split(" db=")[1] == update.split(" db=")[1]
    assert not Path(update.split(" db=")[1]).parent.exists()
    assert sum(line.startswith("curl ") and KEV_URL in line for line in trace) == 1
    evidence = root / "edge evidence"
    assert {path.name for path in evidence.iterdir()} == {
        "edge-index.json",
        "cisa-kev.json",
        "release-amd64.json",
        "release-arm64.json",
        "inventory-amd64.json",
        "inventory-arm64.json",
    }
    for arch in ("amd64", "arm64"):
        assert json.loads((evidence / f"inventory-{arch}.json").read_text(encoding="utf-8")) == {
            "inventory_sha256": FINGERPRINT
        }
    summary = (root / "summary.md").read_text(encoding="utf-8")
    assert all(digest in summary for digest in (INDEX, AMD64, ARM64))
    assert "release-arm64.json" in summary


@pytest.mark.parametrize("digest", ["edge", "sha256:" + "A" * 64, "sha256:" + "a" * 63])
def test_rejects_non_digest_input_before_looking_up_images(
    scanner: tuple[Path, dict[str, str]], digest: str
) -> None:
    result = _run(scanner, digest=digest)
    assert result.returncode != 0
    assert not any(line.startswith("docker ") for line in _trace(scanner[0]))


@pytest.mark.parametrize(
    "env",
    [
        {"PB_SCAN_SCOPE_ERROR": "1"},
        {"PB_SCAN_LIVE_RUNTIME": INDEX},
        {"PB_SCAN_LIVE_BUILDER": INDEX},
        {"PB_SCAN_DB_ERROR": "1"},
        {"PB_SCAN_KEV_ERROR": "1"},
        {"PB_SCAN_AMD64_RESULT": "1"},
        {"PB_SCAN_ARM64_RESULT": "3"},
        {"PB_SCAN_REJECT_ARCH": "amd64"},
        {"PB_SCAN_REJECT_ARCH": "arm64"},
        {"PB_SCAN_MISMATCH_ARCH": "amd64"},
        {"PB_SCAN_MISMATCH_ARCH": "arm64"},
        {"PB_SCAN_LATE_RUNTIME": INDEX},
        {"PB_SCAN_LATE_SCOPE_ERROR": "1"},
    ],
)
def test_fails_closed_on_any_incomplete_or_unreviewed_evidence(
    scanner: tuple[Path, dict[str, str]], env: dict[str, str]
) -> None:
    result = _run(scanner, **env)
    assert result.returncode != 0
    assert not (scanner[0] / "summary.md").exists()


@pytest.mark.parametrize(
    "descriptors",
    [
        [_manifest(AMD64, "amd64")],
        [_manifest(AMD64, "amd64"), _manifest(ARM64, "arm64"), _manifest(ARM64, "amd64")],
        [_manifest(AMD64, "amd64"), _manifest(ARM64, "arm64"), _manifest(INDEX, "s390x")],
        [_manifest(AMD64, "amd64"), _manifest(AMD64, "arm64")],
        [_manifest(INDEX, "amd64"), _manifest(ARM64, "arm64")],
        [_manifest(AMD64, "amd64"), _manifest("not-a-digest", "arm64")],
    ],
)
def test_rejects_ambiguous_or_unscanned_runnable_platforms(
    scanner: tuple[Path, dict[str, str]], descriptors: list[dict[str, object]]
) -> None:
    _write_index(scanner[0] / "mock-index.json", descriptors)
    result = _run(scanner)
    assert result.returncode != 0
    assert not any(line.startswith("grype ") for line in _trace(scanner[0]))


def test_rejects_different_source_base_selection_before_registry_lookup(
    scanner: tuple[Path, dict[str, str]],
) -> None:
    (scanner[0] / "docker/Dockerfile").write_text("FROM busybox AS runtime\n", encoding="utf-8")
    result = _run(scanner)
    assert result.returncode != 0
    assert not any(line.startswith("docker ") for line in _trace(scanner[0]))


def test_does_not_use_stale_reports(scanner: tuple[Path, dict[str, str]]) -> None:
    evidence = scanner[0] / "edge evidence"
    evidence.mkdir()
    stale = evidence / ".old.json"
    stale.write_text("stale", encoding="utf-8")
    result = _run(scanner)
    assert result.returncode != 0
    assert "must be empty" in result.stderr
    assert stale.read_text(encoding="utf-8") == "stale"
    assert not any(line.startswith("grype ") for line in _trace(scanner[0]))
