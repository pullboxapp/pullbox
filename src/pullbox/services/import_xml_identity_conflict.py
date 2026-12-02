"""Strong identity disagreements that require a fresh source check before matching."""

from typing import Any

PAIRED_CV_CONFLICT = "paired_comicvine_identity_conflict"
RECHECK_IDENTITY_MESSAGES = {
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
