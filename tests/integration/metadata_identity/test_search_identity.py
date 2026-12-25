"""Search reads saved publication evidence without changing acquisition identity."""

from datetime import date

from sqlalchemy import event

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series, SeriesType
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.providers.metadata.locg import Publication
from pullbox.schemas.publication import PublicationRead
from pullbox.services.airdcpp_search_coordinator import _query_pattern
from pullbox.services.direct_search_coordinator import _build_intent
from pullbox.services.publication_classification import classification, record_locg_issue
from pullbox.services.search_query_helpers import build_issue_queries
from pullbox.services.search_targets import (
    IssueSearchTarget,
    load_issue_search_target,
    load_series_wanted_search_targets,
    load_wanted_issue_search_targets,
    load_wanted_issue_search_targets_by_ids,
)
from pullbox.services.story_arc_search_targets import load_story_arc_missing_search_targets


def _terms(target, mode="fast"):
    return [q.series_title for q in build_issue_queries(target, mode=mode)]


def test_existing_edition_keyword_is_never_repeated_in_search_terms():
    target = IssueSearchTarget(
        1, 1, "X-Men: Blue & Gold - Bloodties Omnibus HC", 1, IssueType.OMNIBUS
    )
    for mode in ("fast", "deep"):
        assert all(q.count("Omnibus") == 1 for q in _terms(target, mode))


def test_explicit_volume_does_not_strip_a_suffixed_issue_number():
    target = IssueSearchTarget(
        1, 1, "Example", 1, IssueType.ISSUE, issue_number_text="1AU", issue_title="Book Two"
    )
    assert _query_pattern(target) == "Example 1AU"
    assert _build_intent(target).issue_number == "1AU"
    assert "Example 1AU" in _terms(target)


def test_collection_without_binding_uses_the_book_not_an_invented_format():
    target = IssueSearchTarget(
        1,
        1,
        "Example",
        1,
        IssueType.ISSUE,
        series_issue_count=1,
        publication_year=2023,
        publication=PublicationRead(publication_type="collected_edition"),
    )
    assert "Example 2023" in _terms(target)
    assert _build_intent(target).issue_type == "volume"
    assert not any("HC" in q or "TPB" in q for q in _terms(target, "deep"))


def test_placeholder_year_does_not_break_direct_search_or_become_a_query():
    target = IssueSearchTarget(
        1,
        1,
        "Absolute Batman",
        28,
        IssueType.ISSUE,
        series_year=2024,
        release_year=9999,
        store_year=9999,
    )
    intent = _build_intent(target)
    assert intent.release_year is None
    assert intent.year == 2024
    assert all("9999" not in term for term in _terms(target, "deep"))
    assert target.store_year == 9999


async def test_designation_override_and_protected_blank_only_change_discovery(identity_probe_db):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
    from pullbox.services.issue_library_editor import read_issue_library, save_issue_library

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(title="Example", sort_title="Example", series_type=SeriesType.ANNUAL)
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, issue_type=IssueType.ISSUE)
        db.add(issue)
        await db.flush()
        target = await load_issue_search_target(db, issue.id)
        assert "Example Annual 1" in _terms(target)
    for edit, expected in [
        ({"source": "custom", "value": "special", "protect": True}, "special"),
        ({"source": "clear", "protect": True}, "issue"),
    ]:
        async with factory.begin() as db:
            form = await read_issue_library(db, issue.id)
            await save_issue_library(
                db,
                issue.id,
                IssueMetadataEditorReview.model_validate(
                    {"library_revision": form.revision, "edits": {"issue_designation": edit}}
                ),
            )
        async with factory() as db:
            target = await load_issue_search_target(db, issue.id)
            assert _build_intent(target).issue_type == expected
            assert target.issue_type == IssueType.ISSUE
            assert "Example Annual 1" not in _terms(target)
            assert ("Example Special 1" in _terms(target)) == (expected == "special")


async def test_saved_identity_is_shared_by_manual_wanted_and_arc_searches(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(
            title="Daredevil",
            sort_title="Daredevil",
            year_start=2026,
            publisher=Publisher(name="Marvel Comics"),
            language="en-US",
            alternate_names=["Daredevil", "The Man Without Fear", "THE MAN WITHOUT FEAR"],
            monitored=True,
        )
        arc = StoryArc(name="A run")
        db.add_all([series, arc])
        await db.flush()
        issues = [
            Issue(
                series_id=series.id,
                issue_number=n,
                issue_number_text=str(n),
                status=IssueStatus.WANTED,
            )
            for n in range(1, 14)
        ]
        issue = issues[0]
        issue.alternative_number = "688"
        issue.publication_date_iso = "2025-12"
        issue.publication_date_precision = "month"
        issue.publication_date_uncertain = False
        db.add_all(issues)
        await db.flush()
        db.add(
            IssueStoryArc(
                story_arc_id=arc.id,
                issue_id=issue.id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
        )

    calls = []

    def count(*args):
        calls.append(1)

    async with factory() as db:
        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            one = await load_issue_search_target(db, issue.id)
            singleton = len(calls)
            calls.clear()
            batch = await load_series_wanted_search_targets(db, series.id)
            assert len(batch) == 13
            assert len(calls) <= singleton + 1
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)
        assert one == batch[0] == (await load_wanted_issue_search_targets(db))[0]
        assert [one] == await load_wanted_issue_search_targets_by_ids(db, [issue.id])
        assert [one] == await load_story_arc_missing_search_targets(db, arc.id)
        assert one.effective_issue_number_text == "1"
        assert one.year_context.publication_years == ()
        assert "Daredevil 001" in _terms(one)
        deep = _terms(one, "deep")
        assert "Daredevil 688" in deep
        assert "Daredevil 2025" in deep
        assert "The Man Without Fear 1" in deep
        assert len({t.casefold() for t in deep}) == len(deep)
        intent = _build_intent(one)
        assert (intent.publisher, intent.language) == ("Marvel Comics", "en")
        assert intent.alternate_titles == ["The Man Without Fear"]
        assert intent.issue_number == "1"
        assert _query_pattern(one) == "Daredevil 1"
        assert not db.dirty and not db.new


async def test_verified_book_identity_does_not_replace_tracking_or_matching(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(
            title="Star Wars Legends: Legacy Omnibus",
            sort_title="Legacy",
            series_type=SeriesType.OMNIBUS,
            year_start=2025,
            volume="99",
        )
        db.add(series)
        await db.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_type=IssueType.VOLUME,
            store_date=date(2026, 1, 1),
        )
        db.add(issue)
        await db.flush()
        link = IssueExternalIdentity(
            issue_id=issue.id,
            external_id="702",
            identity_namespace=IdentityNamespace.LOCG,
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        db.add(link)
        await db.flush()
        await record_locg_issue(db, link, Publication(id=702, title="Legacy Omnibus Vol. 2 HC"))
        await db.flush()
        target = await load_issue_search_target(db, issue.id)
        fast = _terms(target)
        assert "Star Wars Legends Legacy Omnibus HC 2" in fast
        assert "Star Wars Legends Legacy Omnibus Vol 2" in fast
        assert "Star Wars Legends Legacy Omnibus Vol 1" not in fast
        assert all("Omnibus Omnibus" not in q and "99" not in q for q in fast)
        assert target.publication == await classification(
            db, series, issue.id, editor=True, issue_type=issue.issue_type
        )
        assert target.issue_type == IssueType.VOLUME
        assert target.effective_issue_number_text == "1"
        assert _build_intent(target).volume == "2"
        assert _build_intent(target).issue_number == "1"
        assert _query_pattern(target).endswith(" 2")
        link.revision += 1
        await db.flush()
        stale = await load_issue_search_target(db, issue.id)
        assert not any("HC 2" in q for q in _terms(stale))
        assert _build_intent(stale).volume == "1"


async def test_book_title_and_alternative_number_do_not_expand_uncertain_data(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(
            title="Essential Judge Dredd: Tour of Duty",
            sort_title="Dredd",
            alternate_names=[f"Alias {n}" for n in range(40)],
        )
        db.add(series)
        await db.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            title="Book One",
            issue_type=IssueType.ISSUE,
            alternative_number="688",
            legacy_number="689",
            publication_date_iso="2023",
            publication_date_precision="year",
            publication_date_uncertain=True,
        )
        db.add(issue)
        await db.flush()
        target = await load_issue_search_target(db, issue.id)
        assert "Essential Judge Dredd Tour of Duty Book One" in _terms(target)
        assert target.issue_type == IssueType.ISSUE
        assert len(_terms(target)) <= 6
        deep = _terms(target, "deep")
        assert len(deep) <= 12
        assert all("2023" not in q and "688" not in q and "689" not in q for q in deep)
        assert len(_build_intent(target).alternate_titles) <= 25
