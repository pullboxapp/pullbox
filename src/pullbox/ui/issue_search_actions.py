"""Project existing manual acquisition routes into one reviewable row action."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from pullbox.core.issue_numbers import normalize_issue_number_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession


async def manual_grab_blocked(session: AsyncSession, issue_id: int) -> str | None:
    """Apply the same intervention, recovery and submission rules used at commit."""
    from pullbox.api.v1.issues import _check_manual_grab

    try:
        await _check_manual_grab(session, issue_id)
    except HTTPException as error:
        if error.status_code != 409:
            raise
        return str(error.detail)
    return None


def _number(value: object) -> str:
    text = str(value).lstrip("#")
    try:
        return normalize_issue_number_text(text)
    except ValueError:
        return text


def release_action(
    item: Mapping[str, Any],
    *,
    issue: Mapping[str, Any],
    search_log_id: int | None = None,
    release_selection: Mapping[str, Any] | None = None,
    dc_token: str | None = None,
    rejected: bool = False,
    coverage: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Use typed source identity. Never turn a missing grant into an indexer action."""
    if reason := issue.get("grab_blocked"):
        return {"blocked": reason}
    replacement = issue.get("has_library_file", False)
    kind = item.get("source_kind", "indexer")
    result: dict[str, Any]
    if kind == "dc":
        if not dc_token:
            return {"blocked": "Cannot override" if rejected else "Direct Connect unavailable"}
        result = {"dc_route_token": dc_token}
        if rejected:
            result["override_rejection"] = True
        if replacement:
            result["replace_existing_file"] = True
        destination = "AirDC++"
    elif kind == "direct" and item.get("direct_attempt_id"):
        result = {"direct_attempt_id": item["direct_attempt_id"]}
        destination = "Pullbox direct downloads"
    elif kind == "indexer" and item.get("download_url"):
        result = {
            "download_url": item["download_url"],
            "indexer_name": item["indexer_name"],
            "indexer_id": item.get("indexer_id"),
            "title": item["title"],
            "is_torrent": item.get("is_torrent", False),
            "file_size": item.get("size_bytes") or 0,
            "search_log_id": search_log_id,
        }
        destination = "the torrent client" if result["is_torrent"] else "the Usenet client"
    else:
        return {"blocked": "This release has no available download route."}

    details = item.get("match_details") or {}
    target = issue.get("issue_number_text") or issue.get("issue_number")
    requested = _number(target) if target is not None else ""
    numbers = [_number(n) for n in (coverage or item.get("coverage") or [])]
    if not numbers and not item.get("is_pack") and details.get("parsed_issue") is not None:
        numbers = [_number(details["parsed_issue"])]
    pack = len(numbers) > 1 or item.get("is_pack")
    warning = details.get("review_reason") or item.get("review_reason")
    rejection = (item.get("rejection_reason") or "No reason was provided.") if rejected else None
    if not (warning or rejection or pack) and item.get("auto_grabbable") is False:
        warning = "This release did not meet the automatic download criteria."
    review = None
    if replacement or rejection or pack or warning or numbers != [requested]:
        request = issue.get("series_title") or "Issue"
        if requested:
            request += f" #{requested}"
        coverage_label = ", ".join(f"#{n}" for n in numbers) or "unconfirmed"
        message = [
            f"Requested {request}.",
            f"{item['title']} from {item['indexer_name']} will go to {destination}.",
            f"Coverage is {coverage_label}.",
        ]
        title, confirm = "Review download", "Grab"
        if warning:
            message.append(str(warning))
        if pack:
            title, confirm = "Grab pack?", "Grab pack"
            message.append("The pack may include other issues. Some may not import.")
        if rejection:
            title, confirm = "Grab rejected result?", "Grab anyway"
            message.append(f"Pullbox rejected this result. {rejection}")
            if kind == "dc":
                message.append("File safety and metadata checks still apply before import.")
        if replacement:
            title, confirm = "Download replacement?", "Replace copy"
            message.append(
                "The current file stays in place until replacement succeeds after validation."
            )
        review = {
            "title": title,
            "confirmText": confirm,
            "message": " ".join(message),
            "destructive": replacement,
        }
    return {
        "issueId": issue["id"],
        "seriesId": issue.get("series_id"),
        "title": item["title"],
        "source": item["indexer_name"],
        "result": result,
        "selection": release_selection,
        "expectedFile": issue.get("replacement_identity") if replacement else "missing",
        "review": review,
        "rejection": rejection,
        "blockable": not rejected and kind != "dc",
    }
