"""The library language is independent of region and alternate title languages."""

import json

import pytest

from pullbox.core.archive_metadata_fields import archive_language_code
from pullbox.core.languages import LANGUAGE_OPTIONS
from pullbox.core.series_sidecar import render_series_sidecar
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.metadata_assembly import supplement
from pullbox.services.series_metadata_editor import _validated
from tests.unit.test_archive_metadata_reconciliation import ci, files
from tests.unit.test_metadata_assembly import METRON, NOW, Kind, assemble
from tests.unit.test_metadata_discovery import row


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("en", "en"),
        (" EN ", "en"),
        ("eng", "en"),
        ("English", "en"),
        ("en-US", "en"),
        ("en_GB", "en"),
        ("Spanish", "es"),
        ("es-419", "es"),
        ("FrEnCh", "fr"),
        ("FRE", "fr"),
        ("fra", "fr"),
        ("fr-CA", "fr"),
        ("zh-Hant-HK", "zh"),
        ("zh-Hans", "zh"),
        ("pt_BR", "pt"),
        ("Greek", "el"),
    ],
)
def test_normalize_language_at_the_file_provider_and_editor_boundaries(raw, expected):
    assert archive_language_code(raw) == expected
    assert _validated("language", raw) == expected
    candidate = row(METRON).model_copy(update={"language": raw})
    assert assemble([candidate]).values.language == expected


@pytest.mark.parametrize(
    "raw",
    [
        "zz",
        "xxx",
        "und",
        "mul",
        "English, French",
        "en/fr",
        "English-US",
        "zh-Wxyz",
        "en-12",
        "fr-XX",
        "en--US",
        "en-US-extra",
        "en - French",
    ],
)
def test_do_not_guess_languages_or_truncate_malformed_tags(raw):
    assert archive_language_code(raw) is None
    with pytest.raises(ValueError):
        _validated("language", raw)
    candidate = row(METRON).model_copy(update={"language": raw})
    assert assemble([candidate]).values.language is None


def test_language_options_are_unique_and_round_trip_by_code_and_name():
    assert len(LANGUAGE_OPTIONS) == len(dict(LANGUAGE_OPTIONS)) == 183
    for code, label in LANGUAGE_OPTIONS:
        assert label.startswith(f"{code} - ")
        assert archive_language_code(label[5:]) == archive_language_code(code) == code


def test_unknown_archive_value_is_held_for_review_not_adopted():
    archive = reconcile_archive_metadata(files(ci("<LanguageISO>en/fr</LanguageISO>")))
    result = assemble([], archive=archive)
    assert result.values.language is None
    assert "archive:series:language:disagreement" in result.diagnostics


def test_legacy_supplement_and_refresh_respect_language_protection():
    saved = assemble([])
    assert supplement(saved, {"language": "English"}, NOW).values.language == "en"
    assert supplement(saved, {"language": "mul"}, NOW).values.language is None
    candidate = row(METRON).model_copy(update={"language": "en"})
    locked = assemble([candidate], overrides=frozenset({"language"}))
    assert locked.values.language is None
    assert assemble([candidate], previous=locked, replace_managed=True).values.language is None
    previous = assemble([candidate])
    for legacy in ("English", "mul"):
        before = previous.model_copy(
            update={"values": previous.values.model_copy(update={"language": legacy})}
        )
        refreshed = assemble([candidate], previous=before, replace_managed=True)
        assert refreshed.values.language == ("en" if legacy == "English" else legacy)


def test_sidecar_refresh_recognizes_aliases_but_preserves_conflicts():
    def render(language, original):
        snapshot = MetadataSnapshot(
            entity_kind=Kind.SERIES,
            identities=(),
            values=MetadataValues(title="Night", language=language),
        )
        return render_series_sidecar(
            snapshot,
            (),
            original,
            updated_at=NOW,
            refresh_baseline=MetadataValues(title="Night", language="en"),
        )

    saved = json.loads(
        render("English", b'{"Language":"en-US","metadata":{"language":"ENG","keep":1}}')
    )
    assert saved["Language"] == saved["metadata"]["language"] == "en"
    assert saved["metadata"]["keep"] == 1
    assert saved["pullbox"]["snapshot"]["values"]["language"] == "en"
    saved["pullbox"]["snapshot"]["values"]["language"] = "English"
    assert json.loads(render("en", json.dumps(saved).encode()))["Language"] == "en"
    for other in ("fr", "English and French", "unknown"):
        saved["metadata"]["language"] = other
        with pytest.raises(ValueError):
            render("en", json.dumps(saved).encode())
