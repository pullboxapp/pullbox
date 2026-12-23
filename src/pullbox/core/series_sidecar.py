"""Bounded JSON output from the same canonical snapshot used by archive writers."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_plain_text import plain_description_snapshot
from pullbox.core.series_codes import SERIES_CODES
from pullbox.core.source_sidecars import parse_source_sidecar
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues

MAX_SIDECAR_BYTES = 1024 * 1024
_REFRESH_CONFLICT = (
    "Existing series.json metadata differs from the library. Review the file before replacing it."
)
_PRIVATE_KEY = re.compile(r"(?:password|credential|api[_-]?key|access[_-]?token|secret)", re.I)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Existing series.json contains duplicate keys. Review it first.")
        result[key] = value
    return result


def _safe(value: object, *, depth: int = 0) -> None:
    if depth > 20:
        raise ValueError("Existing series.json is too deeply nested. Review it first.")
    if isinstance(value, dict):
        for key, item in value.items():
            if _PRIVATE_KEY.search(key):
                raise ValueError(
                    "Existing series.json contains private configuration. Review it first."
                )
            _safe(item, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            _safe(item, depth=depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Existing series.json contains invalid numeric values. Review it first.")
    elif isinstance(value, str):
        if (
            PurePosixPath(value).is_absolute()
            or PureWindowsPath(value).is_absolute()
            or value.startswith(("../", "..\\", "file:"))
        ):
            raise ValueError("Existing series.json contains filesystem paths. Review it first.")
        try:
            url = urlsplit(value)
        except ValueError:
            return
        if url.scheme in {"http", "https"} and (
            url.username or url.password or _PRIVATE_KEY.search(url.query)
        ):
            raise ValueError("Existing series.json contains a private URL. Review it first.")


def read_series_sidecar(payload: bytes | None) -> dict[str, Any]:
    if payload is None:
        return {}
    if len(payload) > MAX_SIDECAR_BYTES:
        raise ValueError("Existing series.json exceeds the 1 MiB safety limit. Review it first.")
    try:
        result = json.loads(payload, object_pairs_hook=_pairs)
        if not isinstance(result, dict):
            raise ValueError("Expected an object")
        _safe(result)
        return result
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(
            "Existing series.json is invalid. Repair it before writing metadata."
        ) from None


def read_compiled_series_evidence(payload: bytes) -> tuple[dict[str, Any], MetadataValues]:
    """Return claims from our compiled block, never copied verification state."""
    data = read_series_sidecar(payload)
    compiled = data.get("pullbox")
    if (
        not isinstance(compiled, dict)
        or type(compiled.get("schema_version")) is not int
        or compiled.get("schema_version") != 1
    ):
        raise ValueError("Unsupported compiled series sidecar")
    snapshot = MetadataSnapshot.model_validate(compiled.get("snapshot"))
    if snapshot.entity_kind is not MetadataEntityKind.SERIES:
        raise ValueError("Expected a series snapshot")
    return {
        "source": "series.json",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "identities": [
            {"namespace": ref.namespace.value, "kind": "series", "id": ref.external_id}
            for ref in snapshot.identities
            if ref.namespace
            in {IdentityNamespace.COMICVINE, IdentityNamespace.METRON, IdentityNamespace.GCD}
        ],
        "problems": [],
    }, _normalized_codes(snapshot.values)


def _normalized_codes(values: MetadataValues) -> MetadataValues:
    updates = {}
    for field, normalize in SERIES_CODES.items():
        current = getattr(values, field)
        if (code := normalize(current)) and code != current:
            updates[field] = code
    return values.model_copy(update=updates) if updates else values


def series_sidecar_is_current(existing: bytes | None, rendered: bytes) -> bool:
    """Compare after validated rendering, never for publication or replay authorization."""
    if existing is None:
        return False
    old, new = json.loads(existing), json.loads(rendered)
    if old == new:
        return True
    # Re-reading the same evidence updates the library's clock, not the file's facts.
    # Source revision dates, release evidence, user fields and all other keys still count.
    for doc in (old, new):
        block = doc.get("pullbox")
        if not isinstance(block, dict):
            return False
        if isinstance(block.get("updated_at"), str):
            block["updated_at"] = ""
        for origin in block["snapshot"].get("origins", []):
            origin.pop("observed_at", None)
    return bool(old == new)


def _sidecar_fields(values: MetadataValues) -> dict[str, object]:
    return {
        "name": values.title,
        "year": values.year_start,
        "publisher": values.publisher,
        "booktype": "Print" if values.series_type == "standard" else values.series_type,
        "status": values.status,
        "total_issues": values.issue_count,
    }


def unlink_series_sidecar(
    payload: bytes, before: MetadataSnapshot, after: MetadataSnapshot, updated_at: datetime
) -> bytes:
    """Remove only verified references and exact managed values, never adopt local edits."""
    data = read_series_sidecar(payload)
    original = read_series_sidecar(payload)
    removed = {
        ref.namespace: ref.external_id for ref in before.identities if ref not in after.identities
    }
    cv = next(
        (r.external_id for r in before.identities if r.namespace == IdentityNamespace.COMICVINE),
        None,
    )
    legacy = parse_source_sidecar(payload.decode("utf-8"))
    if legacy.get("_identity_conflicts") or (
        legacy.get("comicid") is not None and str(legacy["comicid"]) != cv
    ):
        raise ValueError(_REFRESH_CONFLICT)
    before, after = plain_description_snapshot(before), plain_description_snapshot(after)
    prior = data.get("pullbox")
    if prior is not None:
        if not isinstance(prior, dict) or prior.get("schema_version") != 1:
            raise ValueError(_REFRESH_CONFLICT)
        saved = MetadataSnapshot.model_validate(prior.get("snapshot"))
        if saved.entity_kind != MetadataEntityKind.SERIES or not set(saved.identities) <= set(
            before.identities
        ):
            raise ValueError(_REFRESH_CONFLICT)
        if any(
            v is not None and v not in (getattr(before.values, k), getattr(after.values, k))
            for k in type(saved.values).model_fields
            if (v := getattr(saved.values, k)) is not None
        ):
            raise ValueError(_REFRESH_CONFLICT)
        links = prior.get("links", {})
        if not isinstance(links, dict):
            raise ValueError(_REFRESH_CONFLICT)
        for namespace in removed:
            links.pop(namespace.value, None)
        prior["snapshot"] = after.model_dump(mode="json")
        if data != original:
            prior["updated_at"] = updated_at.isoformat()
    aliases = {
        "year": "year_start",
        "summary": "description",
        "volumecount": "volume_count",
        "cover_url": "image_url",
    }
    cv_keys = {"comicid", "comicvine_id", "comicvineid", "cv_vol_id", "cvid"}
    existing = before.values.model_dump(mode="json")
    updated = after.values.model_dump(mode="json")
    for layer in [data, *(v for k, v in data.items() if k.casefold() == "metadata")]:
        if not isinstance(layer, dict):
            raise ValueError(_REFRESH_CONFLICT)
        for key in list(layer):
            name = key.casefold()
            field = aliases.get(name, name)
            if name in cv_keys and IdentityNamespace.COMICVINE in removed:
                if layer[key] is not None and str(layer[key]) != cv:
                    raise ValueError(_REFRESH_CONFLICT)
                del layer[key]
            elif field in existing and existing[field] != updated[field]:
                if layer[key] not in (None, existing[field], updated[field]):
                    raise ValueError(_REFRESH_CONFLICT)
                layer[key] = updated[field]
    if original == data:
        return payload
    result = (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    read_series_sidecar(result)
    return result


@dataclass(frozen=True)
class SidecarProviderEvidence:
    source: MetadataSource
    cover_url: str
    verified_count: int | None


def _direct_source(snapshot: MetadataSnapshot, field: str) -> MetadataSource | None:
    origin = next((o for o in snapshot.origins if o.field == field), None)
    if not origin or origin.user_override or origin.copied_from or origin.derivation:
        return None
    return origin.source


def _cover_baseline(
    baseline: MetadataValues,
    previous: MetadataSnapshot,
    current: MetadataSnapshot,
    evidence: tuple[SidecarProviderEvidence, ...],
) -> MetadataValues:
    """A stale provider cover is not a user edit. Never trust the file's attribution alone."""
    if not evidence or set(previous.identities) != set(current.identities):
        return baseline
    by_source = {item.source: item for item in evidence}
    old_source = _direct_source(previous, "image_url")
    new_source = _direct_source(current, "image_url")
    if not old_source or not new_source:
        return baseline
    old, new = by_source.get(old_source), by_source.get(new_source)
    if (
        not old
        or not new
        or old.cover_url != previous.values.image_url
        or new.cover_url != current.values.image_url
        or old.cover_url == new.cover_url
    ):
        return baseline
    baseline = baseline.model_copy(update={"image_url": old.cover_url})
    # A previous failed write may also predate catalog growth. The old count
    # must match both the provider total and its verified library membership.
    if (
        old.verified_count is not None
        and old.verified_count == previous.values.issue_count
        and _direct_source(previous, "issue_count") == old_source
    ):
        baseline = baseline.model_copy(update={"issue_count": old.verified_count})
    return baseline


def render_series_sidecar(
    snapshot: MetadataSnapshot,
    aliases: tuple[str, ...],
    existing: bytes | None,
    *,
    updated_at: datetime,
    edited_fields: frozenset[str] = frozenset(),
    refresh_baseline: MetadataValues | None = None,
    previous_catalog: MetadataSnapshot | None = None,
    provider_evidence: tuple[SidecarProviderEvidence, ...] = (),
) -> bytes:
    """Keep safe user keys; never turn sidecar IDs into verified library identities."""
    if snapshot.entity_kind is not MetadataEntityKind.SERIES:
        raise ValueError("A series sidecar requires a series snapshot.")
    data = read_series_sidecar(existing)
    refs = {ref.namespace.value: ref.external_id for ref in snapshot.identities}
    legacy = parse_source_sidecar(existing.decode("utf-8") if existing else "")
    if legacy.get("_identity_conflicts") or (
        legacy.get("comicid") is not None
        and str(legacy["comicid"]) != refs.get(IdentityNamespace.COMICVINE.value)
    ):
        raise ValueError(
            "Existing series.json identifies a different series. Review the match first."
        )
    snapshot = plain_description_snapshot(snapshot)
    snapshot = snapshot.model_copy(update={"values": _normalized_codes(snapshot.values)})
    if refresh_baseline:
        refresh_baseline = _normalized_codes(refresh_baseline)
    prior = data.get("pullbox")
    if prior is not None:
        if not isinstance(prior, dict) or prior.get("schema_version") != 1:
            raise ValueError("Existing Pullbox sidecar version is unsupported. Review it first.")
        previous = MetadataSnapshot.model_validate(prior.get("snapshot"))
        if previous.entity_kind is not MetadataEntityKind.SERIES or not set(
            previous.identities
        ) <= set(snapshot.identities):
            raise ValueError(
                "Existing series.json provider identities disagree. Review the match first."
            )
        if refresh_baseline is not None:
            # A provider refresh is not approval to replace independent file edits.
            refresh_baseline = _cover_baseline(
                refresh_baseline, previous, snapshot, provider_evidence
            )
            if (
                previous_catalog is not None
                and previous.identities == previous_catalog.identities
                and previous.values.issue_count == previous_catalog.values.issue_count
                and 0 < (previous.values.issue_count or 0) < (snapshot.values.issue_count or 0)
                and any(
                    item.field == "issue_count" and item in previous_catalog.origins
                    for item in previous.origins
                )
            ):
                # The ordinary comparison below still checks every top-level and
                # nested count alias, and every unrelated field, independently.
                refresh_baseline = refresh_baseline.model_copy(
                    update={"issue_count": previous.values.issue_count}
                )
            old = plain_description_snapshot(
                snapshot.model_copy(update={"values": refresh_baseline})
            )
            prior_values = _normalized_codes(previous.values)
            for field in type(previous.values).model_fields:
                saved = getattr(prior_values, field)
                if saved is not None and saved not in (
                    getattr(old.values, field),
                    getattr(snapshot.values, field),
                ):
                    raise ValueError(_REFRESH_CONFLICT)
    values = snapshot.values
    fields = _sidecar_fields(values)
    baseline = _sidecar_fields(refresh_baseline) if refresh_baseline else None
    if IdentityNamespace.COMICVINE.value in refs:
        fields["comicid"] = int(refs[IdentityNamespace.COMICVINE.value])
    metadata_keys = [key for key in data if key.casefold() == "metadata"]
    layers = [data]
    for key in metadata_keys:
        nested = data[key]
        if not isinstance(nested, dict):
            raise ValueError("Existing Mylar metadata is invalid. Review it first.")
        layers.append(nested)
    aliases_by_field = {
        "name": {"name", "series", "title"},
        "year": {"year", "year_start"},
        "status": {"status", "series_status"},
        "total_issues": {"total_issues", "issue_count"},
        "booktype": {"booktype", "series_type", "type"},
        "comicid": {"comicid", "comicvine_id", "comicvineid", "cv_vol_id", "cvid"},
    }
    # Only explicit edits claim these previously preserved legacy metadata keys.
    editable_aliases = {
        "description": {"description", "summary"},
        "sort_title": {"sort_title"},
        "year_end": {"year_end"},
        "volume": {"volume"},
        "volume_count": {"volume_count", "volumecount"},
        "language": {"language"},
        "archive_format": {"archive_format"},
        "imprint": {"imprint"},
        "country": {"country"},
        "year_start_uncertain": {"year_start_uncertain"},
        "year_end_uncertain": {"year_end_uncertain"},
        "publication_frequency": {"publication_frequency"},
        "color": {"color"},
        "dimensions": {"dimensions"},
        "paper_stock": {"paper_stock"},
        "binding": {"binding"},
        "publication_notes": {"publication_notes"},
        "genres": {"genres"},
        "keywords": {"keywords"},
    }
    # Only reconcile equivalent public spellings. A real disagreement on refresh
    # requires review, and an unrelated editor save must not replace it.
    for field, normalize in SERIES_CODES.items():
        if field in edited_fields or not (code := normalize(getattr(values, field))):
            continue
        conflicting = any(
            not isinstance(raw, str) or normalize(raw) != code
            for layer in layers
            for key, raw in layer.items()
            if key.casefold() == field and raw not in (None, "")
        )
        if conflicting and refresh_baseline:
            raise ValueError(_REFRESH_CONFLICT)
        if not conflicting:
            edited_fields = edited_fields | {field}
    for field in edited_fields & editable_aliases.keys():
        field_value = getattr(values, field)
        fields[field] = list(field_value) if isinstance(field_value, tuple) else field_value
        aliases_by_field[field] = editable_aliases[field]
    # Update every recognized layer, including cleared values and case variants.
    for layer in layers:
        for name, value in fields.items():
            for key in tuple(layer):
                if key.casefold() in aliases_by_field.get(name, {name}):
                    if (
                        baseline is not None
                        and name in baseline
                        and layer[key] not in (None, baseline[name], value)
                    ):
                        raise ValueError(_REFRESH_CONFLICT)
                    layer[key] = value
    destination = layers[-1]
    destination.update(fields)
    compiled = {
        **(
            {key: value for key, value in prior.items() if key != "updated_at"}
            if isinstance(prior, dict)
            else {}
        ),
        "schema_version": 1,
        "snapshot": snapshot.model_dump(mode="json"),
        "aliases": list(aliases),
        "links": {
            key: template.format(value)
            for key, template in {
                "comicvine": "https://comicvine.gamespot.com/volume/4050-{}/",
                "metron": "https://metron.cloud/series/{}/",
                "gcd": "https://www.comics.org/series/{}/",
            }.items()
            if (value := refs.get(key)) is not None
        },
    }
    # Fresh preview times are not a reason to rewrite an otherwise identical sidecar.
    if isinstance(prior, dict):
        comparison = {key: value for key, value in prior.items() if key != "updated_at"}
        if comparison == compiled:
            compiled["updated_at"] = prior.get("updated_at")
        else:
            compiled["updated_at"] = updated_at.isoformat()
    else:
        compiled["updated_at"] = updated_at.isoformat()
    data["pullbox"] = compiled
    _safe(data)
    encoded = (
        json.dumps(data, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode()
    if len(encoded) > MAX_SIDECAR_BYTES:
        raise ValueError("Compiled series.json exceeds the 1 MiB safety limit.")
    return encoded
