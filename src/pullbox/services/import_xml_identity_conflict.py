"""Strong identity disagreements that require a fresh source check before matching."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pullbox.models.issue import Issue
    from pullbox.models.series import Series

PAIRED_CV_CONFLICT = "paired_comicvine_identity_conflict"
LOCAL_CV_CONFLICT = "local_comicvine_identity_conflict"
RECHECK_IDENTITY_MESSAGES = {
    LOCAL_CV_CONFLICT: (
        "Check the embedded metadata and the library issue, then recheck the source "
        "or skip this file."
    ),
    "mixed_folder_comicvine_target_changed": (
        "The library issue no longer agrees with this file's ComicVine series and issue IDs. "
        "Check the source and library metadata, then rescan the folder, or skip this file."
    ),
    "mylar_native_identity_conflict": (
        "Correct the conflicting provider link or source metadata, then recheck "
        "this Mylar file before choosing an issue. You can skip it for now."
    ),
    PAIRED_CV_CONFLICT: (
        "Correct the conflicting ComicVine IDs in ComicInfo.xml or MetronInfo.xml, "
        "then recheck the source. You can also skip this file."
    ),
}


def paired_comicvine_conflict(evidence: dict[str, Any] | None) -> dict[str, Any] | None:
    if not evidence or evidence.get("primary_source") != "comicvine":
        return None
    if "exact_identity_conflict" not in evidence.get("problems", ()):
        return None
    conflicts = []
    for kind in ("series", "issue"):
        ids = sorted(
            {
                ref["id"]
                for ref in evidence.get("identities", ())
                if ref["namespace"] == "comicvine" and ref["kind"] == kind
            }
        )
        if len(ids) > 1:
            conflicts.append({"field": f"comicvine_{kind}_id", "ids": ids})
    if not conflicts:
        return None
    return {
        "kind": "metadata_conflict",
        "conflict_type": PAIRED_CV_CONFLICT,
        "identity_conflicts": conflicts,
        "preserve_series_match": True,
        "rejection_reason": RECHECK_IDENTITY_MESSAGES[PAIRED_CV_CONFLICT],
    }


def local_comicvine_conflict(
    evidence: dict[str, Any] | None, series: Series | None, issue: Issue | None
) -> dict[str, Any] | None:
    """Compare the archive's own claims with a concrete issue, never a guessed catalog target."""
    if (
        issue is None
        or issue.comicvine_id is None
        or not evidence
        or evidence.get("primary_source") not in (None, "comicvine")
        or evidence.get("series_sidecar")
    ):
        return None
    refs = [r for r in evidence.get("identities", ()) if r["namespace"] == "comicvine"]
    issue_ids = {r["id"] for r in refs if r["kind"] == "issue"}
    if len(issue_ids) != 1:
        return None
    volume_ids = {r["id"] for r in refs if r["kind"] == "series"}
    file_issue = next(iter(issue_ids))
    number = evidence.get("number")
    if file_issue != str(issue.comicvine_id):
        detail = (
            f"The file names ComicVine issue {file_issue}; "
            f"the library issue is {issue.comicvine_id}."
        )
    elif (
        series is not None
        and series.id == issue.series_id
        and series.comicvine_id is not None
        and len(volume_ids) == 1
        and str(series.comicvine_id) not in volume_ids
    ):
        detail = (
            f"The file names ComicVine volume {next(iter(volume_ids))}, but library issue "
            f"{file_issue} belongs to volume {series.comicvine_id}."
        )
    elif isinstance(number, str) and number != issue.effective_issue_number_text:
        detail = (
            f"The file identifies ComicVine issue {file_issue} as #{number}; "
            f"the library lists it as #{issue.effective_issue_number_text}."
        )
    else:
        return None
    return {
        "kind": "metadata_conflict",
        "conflict_type": LOCAL_CV_CONFLICT,
        "preserve_series_match": True,
        "rejection_reason": f"{detail} {RECHECK_IDENTITY_MESSAGES[LOCAL_CV_CONFLICT]}",
    }
