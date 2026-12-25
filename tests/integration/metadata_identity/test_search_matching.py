"""Trust saved alternative numbers, never unverified hints or ambiguous aliases."""

from pullbox.models.issue import Issue
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.series import Series
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.search_targets import load_issue_search_target


async def test_manual_alternative_is_exact_unique_and_preserves_the_canonical_number(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        s = Series(title="Daredevil", sort_title="Daredevil", year_start=2026)
        db.add(s)
        await db.flush()
        i = Issue(series_id=s.id, issue_number=1)
        db.add(i)
        await db.flush()
        form = await read_issue_library(db, i.id)
        await save_issue_library(
            db,
            i.id,
            IssueMetadataEditorReview.model_validate(
                {
                    "library_revision": form.revision,
                    "edits": {
                        "alternative_number": {"source": "custom", "value": "688", "protect": True}
                    },
                }
            ),
        )
    async with factory.begin() as db:
        book = IssueEdition(issue_id=i.id, edition_key="library")
        db.add(book)
        await db.flush()
        db.add(
            IssueEditionIdentifier(
                issue_edition_id=book.id,
                scheme="isbn",
                literal="0-306-40615-2",
                normalized="0306406152",
            )
        )
        await db.flush()
        t = await load_issue_search_target(db, i.id)
        assert t.isbn == "9780306406157"
        assert t.verified_alternative and t.effective_issue_number_text == "1"
        db.add(Issue(series_id=s.id, issue_number=688))
        await db.flush()
        collision = await load_issue_search_target(db, i.id)
        assert not collision.verified_alternative
        assert not db.dirty


async def test_protected_binding_and_clear_supersede_provider_and_legacy(identity_probe_db):
    from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.issue import IssueType
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.providers.metadata.locg import Publication
    from pullbox.services.publication_classification import record_locg_issue
    from pullbox.services.search_matching import matching_type

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(title="Example", sort_title="Example")
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_type=IssueType.TPB, issue_number=1)
        db.add(issue)
        await db.flush()
        link = IssueExternalIdentity(
            issue_id=issue.id,
            identity_namespace=IdentityNamespace.LOCG,
            external_id="702",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(link)
        await db.flush()
        await record_locg_issue(db, link, Publication(id=702, title="Example HC"))
        assert matching_type(await load_issue_search_target(db, issue.id)) == IssueType.HC

    for edit, kind in (
        ({"source": "custom", "value": "trade_paperback", "protect": True}, IssueType.TPB),
        ({"source": "clear", "protect": True}, IssueType.VOLUME),
    ):
        async with factory.begin() as db:
            form = await read_issue_library(db, issue.id)
            await save_issue_library(
                db,
                issue.id,
                IssueMetadataEditorReview.model_validate(
                    {"library_revision": form.revision, "edits": {"publication_binding": edit}}
                ),
            )
        async with factory() as db:
            t = await load_issue_search_target(db, issue.id)
            assert t.issue_type == IssueType.TPB
            assert matching_type(t) == kind
            assert t.publication.binding == edit.get("value")
            assert not db.dirty
