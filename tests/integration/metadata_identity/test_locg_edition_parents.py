"""A shared LOCG catalog is a reference, not a second owner of each edition."""

from sqlalchemy import delete, select

from pullbox.models import Issue, Series, User
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import CatalogIssue, CatalogSelection, Publication, SeriesHit
from pullbox.services.locg_series_add import record_edition_identity


async def test_parent_backfill_only_restores_verified_singletons(identity_probe_db):
    from pullbox.models import LocgEditionParent as Parent
    from pullbox.services.locg_edition_parents import backfill

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        user = User(username="editor", password_hash="unused")
        db.add(user)
        await db.flush()
        for number in range(4):
            name = f"Example: Book {number + 1}"
            series = Series(
                title=name,
                sort_title=name,
                year_start=2020,
                issue_count=1,
                series_type=SeriesType.TPB,
            )
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
            db.add(issue)
            await db.flush()
            key = 501 + number
            selection = CatalogSelection(
                SeriesHit(id=15, title="Example", slug="example"),
                (CatalogIssue(key, 1, "1"),),
                "a" * 64,
                Publication(id=key, title=name + " TP", slug=f"example-book-{key}"),
            )
            await record_edition_identity(db, issue, selection, user.id)
        refs = (await db.scalars(select(Parent).order_by(Parent.external_id))).all()
        assert [(p.external_id, p.parent_external_id, p.slug) for p in refs] == [
            (str(i), "15", "example") for i in range(501, 505)
        ]
        await db.execute(delete(Parent))
        tampered = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "503")
        )
        tampered.evidence_locator = tampered.evidence_locator.replace(
            '"external_id": "15"', '"external_id": "18"'
        )
        db.add(Issue(series_id=series.id, issue_number=2, issue_number_text="2"))

    assert await backfill(factory) == 2
    assert await backfill(factory) == 0
    async with factory.begin() as db:
        assert not await db.scalar(select(SeriesExternalIdentity))
        refs = (await db.scalars(select(Parent).order_by(Parent.external_id))).all()
        assert [(p.external_id, p.parent_external_id) for p in refs] == [
            ("501", "15"),
            ("502", "15"),
        ]
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "501")
        )
        assert (await db.scalars(select(Parent.external_id))).all() == ["502"]


async def test_cached_address_must_have_one_corroborated_parent(identity_probe_db):
    from pullbox.services.locg_edition_parents import _addresses
    from tests.api.test_locg_links import seed_releases

    _, factory, _ = identity_probe_db

    def evidence(key, slug, parent=None):
        return {
            "locg_series_id": parent or key,
            "series": {
                "locg_series_id": key,
                "locg_url": f"https://leagueofcomicgeeks.com/comics/series/{key}/{slug}",
            },
        }

    await seed_releases(
        factory,
        evidence(15, "correct"),
        evidence(16, "ambiguous"),
        evidence(16, "other"),
        evidence(17, "mismatch", 19),
        evidence(18, "../../unsafe"),
        upcoming=True,
    )
    async with factory() as db:
        assert await _addresses(db) == {"15": "correct"}
