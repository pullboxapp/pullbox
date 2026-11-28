"""Explicit series corrections must not leave conflicting known JSON values."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.series_sidecar import render_series_sidecar, series_sidecar_is_current
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues


@pytest.mark.parametrize(
    "field,aliases,value",
    [
        ("description", ("description", "summary"), "Corrected description"),
        ("sort_title", ("sort_title",), "Atmos, Planet"),
        ("year_end", ("year_end",), 2026),
        ("volume", ("volume",), "2"),
        ("language", ("language",), "en"),
        ("archive_format", ("archive_format",), "Limited Series"),
    ],
)
@pytest.mark.parametrize("clear", [False, True])
def test_selected_correction_reconciles_recognized_legacy_layers(field, aliases, value, clear):
    values = MetadataValues.model_validate(
        {"title": "Planet Atmos", field: None if clear else value}
    )
    snapshot = MetadataSnapshot(entity_kind=MetadataEntityKind.SERIES, identities=(), values=values)
    previous = {
        **{key.upper(): "old" for key in aliases},
        "metadata": {key: "different" for key in aliases},
        "custom": {"description": "My note must remain"},
        "format": "cbz",
    }
    result = json.loads(
        render_series_sidecar(
            snapshot,
            (),
            json.dumps(previous).encode(),
            updated_at=datetime.now(UTC),
            edited_fields=frozenset({field}),
        )
    )
    for key in aliases:
        assert result[key.upper()] == (None if clear else value)
        assert result["metadata"][key] == (None if clear else value)
    assert result["custom"] == previous["custom"]
    assert result["format"] == "cbz"
    assert result["pullbox"]["snapshot"]["values"][field] == (None if clear else value)


def test_unselected_extension_values_are_not_rewritten_by_ordinary_export():
    snapshot = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES,
        identities=(),
        values=MetadataValues(title="Series", description="Canonical summary"),
    )
    previous = {"description": "Preserved existing value", "volume": "Personal volume"}
    result = json.loads(
        render_series_sidecar(
            snapshot,
            (),
            json.dumps(previous).encode(),
            updated_at=datetime.now(UTC),
        )
    )
    assert result["description"] == previous["description"]
    assert result["volume"] == previous["volume"]


@pytest.mark.parametrize(
    "change", ["clock-only", "value", "source", "source-date", "override", "alias", "custom"]
)
def test_sidecar_freshness_ignores_only_pullbox_observation_times(change):
    then = datetime(2026, 1, 1, tzinfo=UTC)
    later = then + timedelta(days=1)
    origin = FieldOrigin(
        field="title",
        domain="core",
        source="gcd_local",
        observed_at=then,
        source_updated_at=then,
    )
    saved = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES,
        identities=tuple(
            ExternalIdentityRef(ns, MetadataEntityKind.SERIES, "123")
            for ns in (IdentityNamespace.GCD, IdentityNamespace.METRON)
        ),
        origins=(origin,),
        values=MetadataValues(title="Legacy series"),
    )
    original = render_series_sidecar(
        saved, (), b'{"custom":{"observed_at":"retain"}}', updated_at=then
    )
    updates = {"observed_at": later}
    if change == "source":
        updates["source"] = "metron_api"
    if change == "source-date":
        updates["source_updated_at"] = later
    if change == "override":
        updates.update(source=None, source_updated_at=None, user_override=True)
    observed = FieldOrigin.model_validate({**origin.model_dump(), **updates})
    refreshed = saved.model_copy(
        update={
            "origins": (observed,),
            "values": MetadataValues(title="New title") if change == "value" else saved.values,
        }
    )
    rendered = render_series_sidecar(
        refreshed, ("Other name",) if change == "alias" else (), original, updated_at=later
    )
    if change == "custom":
        rendered = rendered.replace(b'"retain"', b'"other"')
    assert original != rendered
    assert series_sidecar_is_current(original, rendered) == (change == "clock-only")
