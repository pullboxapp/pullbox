"""Classification is distinct from titles, legacy type and series numbering."""

import pytest
from sqlalchemy import select

from pullbox.api.v1.issues import _load_issue_response
from pullbox.api.v1.series import _load_series_response, list_series
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publication import comicvine_label, normalize
from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.publication import PublicationClassification
from pullbox.providers.metadata.gcd_api_normalization import series as gcd_series
from pullbox.providers.metadata.locg import IssueDetails, Publication
from pullbox.providers.metadata.metron_normalization import series as metron_series
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.metadata_series_adoption import adopt_source_series_bundle
from pullbox.services.publication_classification import (
    PublicationTarget,
    record_locg_issue,
    record_series,
)
from pullbox.ui.series_registry import registry_publications
from tests.integration.metadata_identity.test_series_adoption import (
    bundle,
    configured_sources,  # noqa: F401
)


@pytest.mark.parametrize(
    ("name", "edition", "ordinal"),
    [
        ("Dark Nights: Death Metal Omnibus HC", "omnibus", None),
        ("Persephone GN HC", None, None),
        ("Star Wars Legends: Legacy Omnibus Vol. 1 HC", "omnibus", 1),
    ],
)
def test_book_suffix_does_not_replace_format(name, edition, ordinal):
    facts = normalize(title=name, label="Hardcover")
    assert facts.binding == "hardcover"
    assert facts.publication_type == ("collected_edition" if edition else "graphic_novel")
    assert facts.publishing_format is None
    assert facts.edition_types == ((edition,) if edition else ())
    assert facts.volume_number == ordinal


def test_gcd_and_metron_keep_publication_evidence_separate_from_legacy_type():
    profile = gcd_series(
        {
            "name": "Death Metal Omnibus",
            "id": 209077,
            "binding": "hardcover with dustjacket",
            "publishing_format": "collected edition",
            "publication_type": {"name": "book"},
        }
    )
    assert getattr(profile, "publishing_format", None) == "collected edition"
    assert profile.publication_type == "book"
    profile = metron_series(
        {
            "name": "Absolute Superman",
            "id": 22,
            "series_type": {"id": 11, "name": "Ongoing Series"},
        },
        detail=True,
    )
    assert profile.series_type == "standard"
    assert profile.publishing_format == "Ongoing Series"


async def test_inherited_classification_survives_reload_but_not_unlink(identity_probe_db):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1", "2"))
    data.series.series_type = "omnibus"
    data.series.title = "Death Metal Omnibus"
    data.series.volume = "12"
    async with factory.begin() as session:
        sid = (await adopt_source_series_bundle(session, data)).series.id
    async with factory.begin() as session:
        saved = await _load_series_response(session, sid)
        classification = getattr(saved, "classification", None)
        assert classification is not None
        assert classification.edition_types == ("omnibus",)
        assert classification.sources["publication_type"] == "metron_api"
        listing = await list_series(None, session, 1, 0, None, None, None, None, "title", "asc")
        assert listing.items[0].id == sid
        assert listing.items[0].owned_count == saved.owned_count == 0
        assert listing.items[0].wanted_count == saved.wanted_count
        iid = await session.scalar(select(Issue.id).where(Issue.series_id == sid).limit(1))
        issue = await _load_issue_response(session, iid)
        assert issue.classification.publication_type == "collected_edition"
        assert "publication_type" in issue.classification.inherited
        assert issue.classification.volume_number is None
        assert issue.title == data.issues[0].title
        link = await session.scalar(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == sid)
        )
        await session.delete(link)
    async with factory() as session:
        after = await _load_issue_response(session, iid)
        assert "metron_api" not in after.classification.sources.values()


async def test_review_projections_keep_verified_sources_separate_and_drop_stale_links(
    identity_probe_db,
):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pullbox.api.v1.import_job_review_actions import list_import_files_response
    from pullbox.models.import_job import ImportedFile, ImportedFileStatus

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1", "2"))
    data.series.series_type = "hardcover"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        ids = list(
            await db.scalars(select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id))
        )
        link = IssueExternalIdentity(
            issue_id=ids[0],
            external_id="702",
            identity_namespace=IdentityNamespace.LOCG,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(link)
        await db.flush()
        await record_locg_issue(db, link, Publication(id=702, title="Example Book One TPB"))
        rows = [
            ImportedFile(
                id=i,
                import_job_id=1,
                import_series_id=1,
                matched_issue_id=i,
                file_path="test.cbz",
                file_name="test.cbz",
                file_size=123,
                file_format="cbz",
                has_comicinfo=False,
                status=ImportedFileStatus.MATCHED,
                is_preferred=False,
                include_in_import=False,
                created_at=datetime.now(UTC),
                diagnostics={},
            )
            for i in ids
        ]
        service = SimpleNamespace(get_files_for_series=AsyncMock(return_value=(rows, len(rows))))

        async def review():
            result = await list_import_files_response(
                service, db, 1, 1, status=None, page=1, page_size=50
            )
            return [r.diagnostics["target_publication_evidence"] for r in result.items]

        first, second = await review()
        assert first["metron_api_series"]["binding"] == "hardcover"
        assert first["locg_issue"]["binding"] == "trade_paperback"
        assert "locg_issue" not in second
        assert all(row.diagnostics == {} for row in rows)
        link.revision += 1
        await db.flush()
        assert "locg_issue" not in (await review())[0]


def test_do_not_invent_a_binding_or_treat_a_story_as_a_book():
    assert normalize(label="Standard", title="Absolute Superman").binding is None
    assert not normalize(title="Absolute Superman").edition_types
    assert normalize(label="Comic").binding is None
    assert normalize(binding="HC/TPB").binding is None
    assert normalize(binding="squarebound; trade paperback").construction == "squarebound"
    assert normalize(title="Legion Omnibus Deluxe Edition HC").edition_types == (
        "deluxe",
        "omnibus",
    )
    assert normalize(title="Alien Book Two TPB").volume_number == 2
    assert normalize(label="Annual", binding="Saddle-stitched").issue_designation == "annual"
    assert comicvine_label("The Last Annual") is None
    assert comicvine_label("Part One: A Story") is None
    assert comicvine_label("HC/TPB") is None
    assert comicvine_label("Vol. 2: Uprising") == "vol. 2"
    assert normalize(label="OGN").edition_types == ("original_graphic_novel",)


async def test_issue_overrides_are_scoped_to_verified_edition_and_revision(identity_probe_db):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1", "2"))
    data.series.series_type = "hardcover"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        first, second = await db.scalars(
            select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id)
        )
        claim = IssueExternalIdentity(
            issue_id=first,
            external_id="702",
            identity_namespace=IdentityNamespace.LOCG,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(claim)
        await db.flush()
        book = Publication(id=702, title="Example Book One TPB")
        await record_locg_issue(
            db,
            claim,
            book,
            IssueDetails(edition_format="Trade Paperback", cover_type="Perfect Bound"),
        )
        await record_locg_issue(db, claim, book)
        await record_locg_issue(db, claim, Publication(id=705, title="Wrong HC"))
        await record_locg_issue(db, claim, Publication(id=702, variant_of=123, title="Variant HC"))
        result = (await _load_issue_response(db, first)).classification
        assert result.binding == "trade_paperback"
        assert result.construction == "perfect_bound" and result.volume_number == 1
        assert result.sources["binding"] == "locg" and "binding" not in result.inherited
        form = await read_issue_library(db, first)
        assert form.values["publication_binding"] == "trade_paperback"
        assert form.source_labels["publication_binding"] == "LOCG"
        assert "publication_binding" not in form.inherited_codes
        locked = await save_issue_library(
            db,
            first,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {"cover_type": {"source": "custom", "value": "Foil", "protect": True}},
                }
            ),
        )
        assert locked.values["construction"] == "perfect_bound"
        assert "construction" not in locked.protected_fields
        sibling = (await _load_issue_response(db, second)).classification
        assert sibling.binding == "hardcover" and "binding" in sibling.inherited
        sibling_form = await read_issue_library(db, second)
        assert sibling_form.inherited_codes["publication_binding"] == "hardcover"
        assert sibling_form.source_labels["publication_binding"] == "Series (Metron)"
        assert sibling.volume_number is None
        assert (await _load_series_response(db, sid)).classification.binding == "hardcover"
        claim.revision += 1
        await db.flush()
        assert (await _load_issue_response(db, first)).classification.binding == "hardcover"
        await db.delete(claim)
        await db.flush()
        assert (
            await db.scalar(
                select(PublicationClassification.id).where(
                    PublicationClassification.issue_identity_id.is_not(None)
                )
            )
            is None
        )


async def _link_gcd(db, sid):
    db.add(
        SeriesExternalIdentity(
            series_id=sid,
            external_id="999",
            identity_namespace=IdentityNamespace.GCD,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
    )
    await db.flush()


async def test_priority_is_applied_on_acceptance_not_on_reads(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.series_type = "hardcover"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        await _link_gcd(db, sid)
        gcd = gcd_series(
            {
                "id": 999,
                "name": "Example",
                "binding": "trade paperback",
                "publishing_format": "graphic novel",
            }
        )
        await record_series(db, sid, [gcd], reviewed_gcd=True)
        assert not (await _load_series_response(db, sid)).classification.conflicts
        await record_series(db, sid, [gcd])
        result = (await _load_series_response(db, sid)).classification
        assert result.binding == "hardcover" and "binding" in result.conflicts
        assert result.publication_type == "graphic_novel"
        targets = [PublicationTarget(sid, "hardcover", None)]
        first = (await registry_publications(db, targets))[sid]
        assert first.label == "Graphic Novel" and "Hardcover" in first.description
        metron = await db.scalar(
            select(MetadataSourceConfig).where(
                MetadataSourceConfig.source == MetadataSource.METRON_API.value
            )
        )
        metron.priority = 99
        await db.flush()
        assert (await _load_series_response(db, sid)).classification == result
        assert (await registry_publications(db, targets))[sid] == first
        assert not db.dirty
        await record_series(db, sid, [gcd])
        result = (await _load_series_response(db, sid)).classification
        assert result.binding == "trade_paperback" and result.sources["binding"] == "gcd_api_v2"
        second = (await registry_publications(db, targets))[sid]
        assert second.label == "Graphic Novel" and "Trade Paperback" in second.description
        assert not db.dirty


async def test_legacy_agreement_does_not_invent_a_preferred_provider(identity_probe_db):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.series_type = "hardcover"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        await _link_gcd(db, sid)
        gcd = gcd_series({"id": 999, "name": "Example", "binding": "hardcover"})
        await record_series(db, sid, [gcd])
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        assert (await read_issue_library(db, iid)).source_labels[
            "publication_binding"
        ] == "Series (Metron)"
        for row in await db.scalars(select(PublicationClassification)):
            row.raw_labels = {k: v for k, v in row.raw_labels.items() if k != "accepted_order"}
        await db.flush()
        facts = (await _load_series_response(db, sid)).classification
        assert facts.binding == "hardcover" and facts.sources["binding"] == "corroborated"
        form = await read_issue_library(db, iid)
        assert form.source_labels["publication_binding"] == "Series (verified providers)"
        assert not db.dirty


async def test_disputed_single_issue_cannot_imply_regular_designation(identity_probe_db):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.publishing_format = "single issue"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        assert (await read_issue_library(db, iid)).values["issue_designation"] == "regular"
        await _link_gcd(db, sid)
        gcd = gcd_series({"id": 999, "name": "Example", "publishing_format": "graphic novel"})
        await record_series(db, sid, [gcd])
        form = await read_issue_library(db, iid)
        assert "publication_type" in form.publication_notes
        assert not form.values["issue_designation"]
        assert form.source_labels["issue_designation"] == "None"


async def test_series_disagreements_withhold_only_disputed_issue_defaults(identity_probe_db):
    from tests.integration.metadata_identity.test_issue_content_rating import review

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1", "2"))
    data.series.publishing_format = "hardcover; squarebound; annual; single issue; print"
    disputed = {
        "publication_binding": "binding",
        "construction": "construction",
        "issue_designation": "issue_designation",
        "publication_type": "publication_type",
    }
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid, sibling = await db.scalars(
            select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id)
        )
        initial = await read_issue_library(db, iid)
        assert initial.inherited_codes["publication_binding"] == "hardcover"
        stale = review(
            initial,
            publication_binding=dict(
                source="custom", value="hardcover", protect=True, pin_inherited=True
            ),
        )
        await _link_gcd(db, sid)
        gcd = gcd_series(
            {
                "id": 999,
                "name": "Example",
                "publishing_format": (
                    "trade paperback; saddle-stitched; special; graphic novel; print"
                ),
            }
        )
        await record_series(db, sid, [gcd])
    async with factory() as db:
        parent = (await _load_series_response(db, sid)).classification
        assert parent.binding == "hardcover"
        assert set(parent.conflicts) == set(disputed.values())
        child = (await _load_issue_response(db, iid)).classification
        assert set(child.conflicts) == set(parent.conflicts)
        form = await read_issue_library(db, iid)
        for key, fact in disputed.items():
            assert getattr(child, fact) is None
            assert fact not in child.inherited and fact not in child.sources
            assert not form.values[key] and form.source_labels[key] == "None"
            assert key not in form.inherited_codes and key not in form.inherited_values
            assert "Series providers disagree" in form.publication_notes[key]
        assert form.inherited_codes["distribution"] == "print"
        assert form.source_labels["distribution"] == "Series (Metron)"
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as db:
            await save_issue_library(db, iid, stale)
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        saved = await save_issue_library(
            db,
            iid,
            review(
                form,
                publication_binding=dict(source="custom", protect=True, value="paperback"),
                construction=dict(source="clear", protect=True),
            ),
        )
        assert saved.values["publication_binding"] == "paperback"
        assert saved.source_labels["publication_binding"] == "Custom"
        assert not saved.values["construction"] and "construction" in saved.protected_fields
        assert not {"publication_binding", "construction"} & saved.publication_notes.keys()
        assert "publication_binding" in (await read_issue_library(db, sibling)).publication_notes
        gcd.publishing_format = data.series.publishing_format
        await record_series(db, sid, [gcd])
    async with factory() as db:
        restored = await read_issue_library(db, sibling)
        assert restored.inherited_codes["publication_binding"] == "hardcover"
        assert not disputed.keys() & restored.publication_notes.keys()
        saved = await read_issue_library(db, iid)
        assert saved.values["publication_binding"] == "paperback"
        assert "construction" not in saved.inherited_codes


async def test_series_evidence_keeps_provider_vocabulary_and_projects_without_rewrite(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.publication_type = "magazine"
    data.series.publishing_format = "one-shot; giveaway"
    data.series.publication_choices = {
        "dimensions": "standard Modern Age US",
        "binding": "saddle-stitched",
    }
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        row = await db.scalar(select(PublicationClassification))
        assert row.raw_labels["publication"] == "magazine"
        assert row.publication_type == "single_issue"
        # A pre-split row retains the original labels, not the new normalized columns.
        row.publication_type = "book"
        row.publishing_format = "collected_edition"
        row.raw_labels = {
            "publication": "book",
            "publishing": "one-shot; collected edition; giveaway",
        }
    async with factory() as db:
        result = (await _load_issue_response(db, iid)).classification
        assert result.publication_type == "collected_edition"
        assert result.publishing_format == "one_shot"
        assert result.distribution == ("giveaway",)
        assert result.sources["distribution"] == "metron_api"
        assert "distribution" in result.inherited
        assert not db.dirty
        row = await db.scalar(select(PublicationClassification))
        assert row.publication_type == "book"


async def test_clearing_issue_distribution_restores_the_run_default(identity_probe_db):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import read_issue_library, save_issue_library

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.publishing_format = "one-shot; print"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        claim = IssueExternalIdentity(
            issue_id=iid,
            external_id="702",
            identity_namespace=IdentityNamespace.LOCG,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(claim)
        await db.flush()
        await record_locg_issue(
            db, claim, Publication(id=702, title="Example"), IssueDetails(edition_format="Giveaway")
        )
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        assert form.values["distribution"] == "giveaway"
        restored = await save_issue_library(
            db,
            iid,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {"distribution": {"source": "clear", "protect": False}},
                }
            ),
        )
        assert restored.values["distribution"] == ""
        assert restored.inherited_values["distribution"] == "Print"
        assert restored.inherited_codes["distribution"] == "print"
        assert restored.source_labels["distribution"] == "Series (Metron)"
        assert (await _load_issue_response(db, iid)).classification.sources[
            "distribution"
        ] == "metron_api"


@pytest.mark.parametrize(
    ("labels", "codes"),
    [
        (
            "annual; print; single issue",
            {
                "issue_designation": "annual",
                "distribution": "print",
                "publication_type": "single_issue",
            },
        ),
        (
            "deluxe edition; trade paperback; squarebound",
            {
                "publication_edition": "deluxe",
                "publication_binding": "trade_paperback",
                "construction": "squarebound",
            },
        ),
    ],
)
async def test_issue_inherits_canonical_provider_codes_without_saving_until_locked(
    identity_probe_db, labels, codes
):
    from tests.integration.metadata_identity.test_issue_content_rating import review

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.publishing_format = labels
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        for key, code in codes.items():
            assert form.inherited_codes[key] == code
            assert form.inherited_values[key] == form.publication_options[key][code]
            assert form.source_labels[key] == "Series (Metron)"
            assert not form.values[key]
        pins = {
            key: dict(source="custom", protect=True, value=code, pin_inherited=True)
            for key, code in codes.items()
        }
        await save_issue_library(db, iid, review(form, **pins))
    async with factory() as db:
        saved = await read_issue_library(db, iid)
        for key, code in codes.items():
            assert key in saved.protected_fields
            assert key not in saved.inherited_codes
            assert saved.values[key] == code
            assert saved.source_labels[key] == "Series (Metron)"


async def test_multiple_distribution_labels_survive_an_unrelated_edit(identity_probe_db):
    from pullbox.services.issue_library_editor import read_issue_library
    from tests.integration.metadata_identity.test_publication_editor import fields, request
    from tests.integration.metadata_identity.test_series_editor_contract import save

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.publishing_format = "one-shot; giveaway; promotional"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
        iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
    rows = await fields(factory, sid)
    assert rows["distribution"].current == ""
    assert "Giveaway, Promotional" in rows["distribution"].reason
    await save(factory, sid, request(volume_count={"action": "set", "value": 2}))
    async with factory() as db:
        form = await read_issue_library(db, iid)
        assert form.inherited_values["distribution"] == "Giveaway, Promotional"
        assert "distribution" not in form.inherited_codes
        assert "Giveaway, Promotional" in form.publication_notes["distribution"]
        assert form.values["distribution"] == ""


async def test_locked_empty_library_binding_is_not_refilled_by_provider(identity_probe_db):
    from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
    from tests.integration.metadata_identity.test_series_editor_contract import save

    _, factory, _ = identity_probe_db
    data = bundle(numbers=("1",))
    data.series.series_type = "hardcover"
    async with factory.begin() as db:
        sid = (await adopt_source_series_bundle(db, data)).series.id
    await save(
        factory,
        sid,
        SeriesMetadataEditorReview.model_validate(
            {"mode": "library_only", "edits": {"binding": {"action": "clear"}}}
        ),
    )
    async with factory() as db:
        assert (await _load_series_response(db, sid)).classification.binding is None
