"""Read-only filesystem reconciliation for one existing catalog series."""

import os
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pullbox.core.archive import ArchiveError, inspect_archive_page_count
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.file_safety import (
    FileSafetyError,
    classify_resource_safety_exception,
    run_safety_checks,
)
from pullbox.core.import_publication import merge_publication_evidence
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.partial_issue import is_story_extract
from pullbox.core.source_metadata import SourceMetadataExtractor
from pullbox.services.download_identity import (
    FileIdentityError,
    embedded_matches,
    filename_matches,
    read_comic_identity,
)
from pullbox.services.import_content_inspection import inspect_import_content
from pullbox.services.import_editions import EDITION_MESSAGES
from pullbox.services.import_placement_edition import disagreement, file_facts
from pullbox.services.import_source_metadata import (
    build_import_metadata_conflict,
    corroborated_import_title_conflict,
)
from pullbox.services.manual_import_identity import ManualIssueIdentityConflictError
from pullbox.services.naming_identity import path_ids
from pullbox.services.registered_binding import stale_binding
from pullbox.services.rescan_checksums import verify_legacy_archive
from pullbox.services.rescan_ownership import (
    can_manage,
    content_proof,
    governing_root,
    identify_move,
)
from pullbox.services.rescan_size import inspect_size
from pullbox.services.search_matching import release_identifiers
from pullbox.services.series_rescan_identity import record_claims, rescan_claims, select_issue

if TYPE_CHECKING:
    from pullbox.services.rescan_checksums import Enrichment
    from pullbox.services.search_targets import IssueSearchTarget

COMIC_EXTENSIONS = frozenset({".cbz", ".cbr", ".cb7", ".cbt", ".pdf", ".epub"})


def _verify(
    path: Path,
    signature: dict[str, int | str],
    context: dict[str, Any],
    registered: dict[str, Any] | None,
    content: dict[str, Any],
    item: dict[str, Any],
    proof: dict[str, int | str] | None = None,
) -> str | None:
    """Return a proposed digest only for explicit review, never registration."""
    unchanged = False
    receipt: Enrichment | None = registered.get("enrichment") if registered else None
    proposed = None
    if registered and registered.get("digest"):
        proof = proof or content_proof(path, signature)
        if receipt and "moved_from" not in item and not receipt.matches_stat(signature):
            raise ValueError("The file changed after ComicInfo enrichment. Review through Import.")
        if proof["content_digest"] == registered["digest"]:
            unchanged = True
        elif receipt and not receipt.digest and receipt.root_id == item["root_id"]:
            proposed = str(proof["content_digest"])
        else:
            raise ValueError(
                "The file checksum changed. Review the file before registering again. "
                "Ownership and the stored checksum were not changed."
            )

    data = read_comic_identity(path, context["max_archive_size"])
    metadata = SourceMetadataExtractor().from_archive_path(path)
    refs = rescan_claims(data, metadata, context["identities"])
    series = context["series"]
    if metadata.diagnostics.get("identity_conflicts"):
        raise ValueError("Embedded or sidecar Comic Vine IDs disagree.")
    if (
        metadata.comicvine_series_id
        and series["comicvine_id"]
        and (metadata.comicvine_series_id != series["comicvine_id"])
    ):
        raise ValueError("Embedded or sidecar metadata identifies a different series.")
    number = metadata.issue_number_text
    if data:
        number = (
            data.comicinfo.issue.issue_number_text
            or data.metroninfo.issue.issue_number_text
            or number
        )
    ids = path_ids(path)
    index = context["identities"]
    # A matching file tag may narrow the candidates for an unnumbered book.
    # It never makes the file an exact XML match or grants managed ownership.
    file_tags = index.names.issue_tags(ids, series["id"], series["comicvine_id"])
    candidates = refs
    if not number and not registered:
        candidates += tuple(ref for ref in file_tags if ref in index.owners)
    issue = select_issue(context, registered, candidates, number, metadata.comicvine_issue_id)
    target: IssueSearchTarget = issue["target"]
    item.update(issue_id=issue["id"], target_number=issue["text"], target_cv_id=issue["cv_id"])
    if reason := index.names.conflict(
        ids,
        target.series_id,
        target.issue_id,
        series_cv=series["comicvine_id"],
        issue_cv=issue["cv_id"],
        evidence=refs,
    ):
        raise ValueError(reason)
    matched_names = [
        (ref.namespace.value, ref.entity_kind.value, ref.external_id, True)
        for ref in (*ids.series, *file_tags)
        if index.owners.get(ref)
        == (target.issue_id if ref.entity_kind == MetadataEntityKind.ISSUE else target.series_id)
    ]
    if matched_names:
        item["verified_name_claims"] = matched_names
    exact = record_claims(item, index, target, refs)
    if not registered and exact and data and all(claim[3] for claim in item["identity_claims"]):
        # A sidecar, filename or number alone cannot grant future write access.
        embedded_ids = {e.identity for e in data.evidence}
        item["verified_issue"] = any(
            ref.entity_kind == MetadataEntityKind.ISSUE
            and (ref in embedded_ids or ref.namespace == IdentityNamespace.LOCG)
            for ref in refs
        )
    if proposed and receipt:
        expected = {
            ExternalIdentityRef(IdentityNamespace.COMICVINE, kind, str(value))
            for kind, value in (
                (MetadataEntityKind.ISSUE, receipt.cv_id),
                (MetadataEntityKind.SERIES, receipt.series_cv_id),
            )
        }
        if (
            not data
            or not expected.issubset(e.identity for e in data.comicinfo.evidence)
            or not expected.issubset(
                context["identities"].check(target.series_id, target.issue_id, refs)
            )
            or data.comicinfo.issue.issue_number_text != target.effective_issue_number_text
            or inspect_archive_page_count(path) != receipt.pages
            or not verify_legacy_archive(path, receipt)
        ):
            raise ValueError("Could not verify the legacy ComicInfo update. Review through Import.")
    if (
        metadata.comicvine_issue_id
        and issue["cv_id"]
        and metadata.comicvine_issue_id != issue["cv_id"]
    ):
        raise ValueError("The embedded Comic Vine issue ID differs from the registered issue.")

    # Preserve explicit Import Review decisions only for the same bytes. A
    # generated file name (Book 2 for catalog #1, for example) is not a new claim.
    placement = (registered or {}).get("publication") if unchanged else None
    generated = (unchanged or proposed) and (registered or {}).get("generated_name") == path.name
    if (
        unchanged
        and registered
        and registered.get("managed")
        and registered.get("binding_proof")
        and exact
        and data
        and stale_binding(path, target, data, context["identities"])
    ):
        item["binding_proof"] = registered["binding_proof"]
    embedded = bool(
        data
        and embedded_matches(
            target,
            data,
            exact,
            unchanged_managed=unchanged,
            reviewed_edition=bool(placement and placement.get("reviewed")),
            reconcile_binding="binding_proof" in item,
        )
    )
    if generated or placement:
        for scheme, wanted, _, code in release_identifiers(target, {path.name}):
            if code and code != wanted:
                raise ValueError(f"The filename {scheme} differs from the library edition.")
    else:
        if is_story_extract(path.name):
            raise ValueError("This is a story-only extract, not a complete issue.")
        merge_publication_evidence(metadata.diagnostics, content)
        offered = file_facts(metadata.diagnostics.get("publication_evidence", {}))
        if conflict_code := disagreement(issue["edition"], offered):
            raise ValueError(EDITION_MESSAGES[conflict_code])
        if issue["edition"] or offered:
            item.update(edition_target=issue["edition"], edition_source=offered)
        if (
            metadata.series_name
            and NameMatcher()
            .match(metadata.series_name, target.series_title, target.alternate_names)
            .similarity
            >= 0.7
        ):
            item["candidate_issue_id"] = issue["id"]
        # A saved edition without a matching checksum is not a proven move.
        saved_edition = next(
            (f for f in context["files"] if f["issue_id"] == issue["id"] and f.get("publication")),
            None,
        )
        if saved_edition:
            item["placement_id"] = saved_edition["id"]
        filename = filename_matches(
            target, path.name, proven=embedded or unchanged, saved_edition=bool(saved_edition)
        )
        if not (unchanged or embedded or filename):
            raise ValueError("Cannot verify the series and issue number. Review through Import.")
        if not unchanged and not exact:
            conflict = build_import_metadata_conflict(
                metadata=metadata,
                target_series_title=target.series_title,
                target_series_year=target.series_year,
                target_issue_number=target.issue_number,
                target_issue_cv_id=issue["cv_id"],
                target_issue_title=target.issue_title,
            ) or corroborated_import_title_conflict(metadata, target.series_title)
            if conflict:
                raise ValueError(str(conflict["rejection_reason"]))

    item["candidate_issue_id"] = issue["id"]
    if proposed:
        return proposed
    if unchanged and registered:
        item.update(
            registered_id=registered["id"],
            registered_digest=registered["digest"],
            registered_managed=registered["managed"],
            registered_publication=placement,
            reason="Verified the post-enrichment checksum."
            if receipt and receipt.digest
            else "Verified the registered file by checksum.",
        )
        if "binding_proof" in item:
            item["reason"] = (
                "Verified the registered edition. Metadata sync can correct the embedded binding."
            )
    else:
        item["reason"] = "Verified the provider issue ID." if exact else "Proven local match."
    return None


def inspect_rescan_file(
    path: Path,
    context: dict[str, Any],
    registered: dict[str, Any] | None = None,
    *,
    approval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {"file_path": str(path), "operation": "rescan", "outcome": "review"}
    if registered:
        item["linked_issue_id"] = registered["issue_id"]
    try:
        if path.is_symlink():
            raise ValueError("Symbolic links need manual review; the rescan does not follow them.")
        path = path.resolve(strict=True)
        item["file_path"] = str(path)
        root = governing_root(path, context["roots"])
        item["root_id"] = root["id"]
        if path.suffix.lower() not in context.get("extensions", COMIC_EXTENSIONS):
            raise ValueError("This file type is not enabled in the import settings.")
        signature = build_file_identity_signature(path)
        # A freshly published managed CBZ can already be complete. Require its
        # saved stat here and the full registered checksum below, never a new match.
        modified = path.stat().st_mtime
        if time.time() - modified < 30 and not (
            registered
            and registered.get("digest")
            and registered.get("owned_stat")
            == (signature["size"], datetime.fromtimestamp(modified, UTC))
        ):
            item["retry_later"] = True
            raise ValueError("File was modified recently. Wait for copying to finish, then rescan.")
        size_proof = None
        try:
            inspection = run_safety_checks(
                path,
                block_dangerous=context["block_dangerous"],
                max_archive_size=context["max_archive_size"],
            )
        except FileSafetyError as exc:
            block = classify_resource_safety_exception(exc)
            if not registered or not block or block.kind != "archive_decompressed_size":
                raise
            measured = inspect_size(path, signature, registered, item["root_id"])
            if not measured:
                raise
            review, size_proof = measured
            scope = registered["size_scope"]
            if approval is not None and (approval != review or scope["approved"]):
                raise ValueError("The size review changed. Rescan again.") from exc
            if not scope["approved"] and approval != review:
                item.update(
                    size_review=review, reason="This comic exceeds the expanded archive size limit."
                )
                return item
            # The exception is limited to this inspection, not the rest of the series.
            item["size_check"] = scope
            context = {**context, "max_archive_size": review["expanded_bytes"]}
            inspection = run_safety_checks(
                path, block_dangerous=True, max_archive_size=review["expanded_bytes"]
            )
        content = inspect_import_content(path, inspection)
        if content.get("file_safety"):
            raise ValueError(
                "Archive has fewer than two pages. Review it through Import before adding it."
            )
        proof = size_proof
        if not registered:
            proof = content_proof(path, signature)
            # Only the owning series can reconcile this edition. A path alone is not proof.
            other_digest = context.get("shared_editions", {}).get(str(path))
            if other_digest and can_manage(
                path, context["folder"], context["series"].get("root_id"), root
            ):
                if proof["content_digest"] != other_digest:
                    raise ValueError(
                        "The checksum of another edition in this folder changed. "
                        "Rescan its series to review the file."
                    )
                item["outcome"] = "other_edition"
                return item
            registered = identify_move(context["files"], proof["content_digest"])
            if registered:
                item["moved_from"] = registered["path"]
        proposed = _verify(path, signature, context, registered, content, item, proof)
        if not registered or "moved_from" in item:
            assert proof is not None
            existing = next(
                (f for f in context["files"] if f["issue_id"] == item["issue_id"]), None
            )
            if not registered and existing and existing.get("managed"):
                raise ValueError(
                    "Cannot verify the original managed copy. Review the file through Import."
                )
            eligible = can_manage(path, context["folder"], context["series"].get("root_id"), root)
            if (
                registered
                and registered.get("managed")
                and (not eligible or registered["root_id"] != root["id"])
            ):
                raise ValueError("The moved file is outside its managed folder or not writable.")
            if eligible and (
                registered.get("managed")
                if registered
                else not existing and item.get("verified_issue")
            ):
                item["managed_folder"] = context["folder"]
                item["managed_digest"] = proof["content_digest"]
            elif not root.get("reference", True):
                raise ValueError(
                    "This root requires a verified managed copy. Review through Import."
                )
        if signature != build_file_identity_signature(path):
            item["retry_later"] = True
            raise ValueError(
                "File changed during inspection. Wait for copying to finish, then rescan."
            )
        if proposed:
            item.update(
                checksum_review=True,
                proposed_digest=proposed,
                signature=signature,
                reason="Pullbox updated ComicInfo.xml after import without saving a new checksum. "
                "Review the current file before confirming its checksum.",
            )
        else:
            item.update(outcome="register", signature=signature)
    except ManualIssueIdentityConflictError as exc:
        item["reason"] = exc.detail
    except FileIdentityError as exc:
        item["reason"] = exc.reason
    except ArchiveError:
        item["reason"] = "Cannot read the embedded identity. Review the archive through Import."
    except FileNotFoundError:
        item.update(
            missing=True,
            reason="File is missing. Check its mount or location; ownership was not changed.",
        )
    except (OSError, ValueError, ConfigurationError, FileSafetyError) as exc:
        item["reason"] = str(exc)
    return item


def plan_series_rescan(context: dict[str, Any]) -> list[dict[str, Any]]:
    """Inspect local candidates before deciding which registrations are unique."""
    folder = Path(context["folder"])
    try:
        folder = folder.resolve(strict=True)
        if not folder.is_dir():
            raise ValueError("Series folder is unavailable. Check the mount before rescanning.")
        governing_root(folder, context["roots"])
        if any(folder == Path(root["path"]).resolve() for root in context["roots"]):
            raise ValueError("Choose a series folder, not an entire library root.")
        paths: set[Path] = set()

        def fail_scan(error: OSError) -> None:
            raise error

        for parent, directories, names in os.walk(folder, followlinks=False, onerror=fail_scan):
            directories[:] = [name for name in directories if not name.startswith(".")]
            for name in names:
                path = Path(parent) / name
                if not name.startswith(".") and path.suffix.lower() in COMIC_EXTENSIONS:
                    paths.add(path)
    except OSError as exc:
        raise ValueError(
            "Series folder is unavailable or unreadable. Check the mount before rescanning."
        ) from exc
    # Check already-linked files outside this folder, but never enumerate their parents.
    paths.update(Path(record["path"]) for record in context["files"])
    paths.difference_update(Path(path) for path in context.get("copy_paths", []))
    registered = {record["path"]: record for record in context["files"]}
    items = []
    for path in sorted(paths):
        item = inspect_rescan_file(path, context, registered.get(str(path)))
        if item["outcome"] != "other_edition":
            items.append(item)
    counts = Counter(item["candidate_issue_id"] for item in items if "candidate_issue_id" in item)
    registered_paths = {record["path"]: record["issue_id"] for record in context["files"]}
    for item in items:
        if "issue_id" in item and counts[item["issue_id"]] > 1:
            if registered_paths.get(item["file_path"]) == item["issue_id"]:
                continue
            item.update(
                outcome="review",
                reason="Multiple files match this issue. Choose a copy through Import review.",
            )
    replacements = {item["issue_id"] for item in items if item["outcome"] == "register"}
    # A proven replacement and its obsolete missing path are one repair, not an
    # additional warning that the user must resolve after that repair succeeds.
    return [
        item
        for item in items
        if not (item.get("missing") and registered_paths.get(item["file_path"]) in replacements)
    ]
