"""Edition checks reduce automatic matches, never manufacture identities or ownership."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.import_publication import add_facts, publication_hint
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.services.import_duplicates import build_duplicate_merge_profile, duplicate_target_state
from pullbox.services.import_file_match_outcomes import (
    apply_matched_file_outcome,
    apply_unmatched_file_outcome,
)
from pullbox.services.import_file_match_targets import load_file_match_target_index
from pullbox.services.import_file_matching import (
    _evaluate_file_match_candidate,
    _load_existing_series_page_target_index,
)
from pullbox.services.import_source_metadata import (
    build_import_metadata_conflict,
    source_metadata_for_import_file,
)
from pullbox.services.semantic_matching import ImportPolicy, SemanticMatchEngine
from pullbox.ui.import_review_tables import _build_import_review_file_detail_row


async def book(db, kind="hc", cv=123, title=None, *, owned=False, filename=None):
    series = Series(
        title="Harbor",
        sort_title="harbor",
        year_start=2020,
        comicvine_id=cv,
        series_type={
            "hc": SeriesType.HARDCOVER,
            "tpb": SeriesType.TPB,
            "issue": SeriesType.STANDARD,
        }.get(kind, SeriesType.VOLUME),
        status=SeriesStatus.ENDED,
        issue_count=1,
    )
    db.add(series)
    await db.flush()
    issue = Issue(
        series_id=series.id,
        comicvine_id=cv + 1000,
        issue_number=1,
        issue_type=IssueType(kind),
        title=title,
        status=IssueStatus.OWNED if owned else IssueStatus.WANTED,
    )
    db.add(issue)
    await db.flush()
    if owned:
        name = filename or f"Harbor (2020) {kind.upper()} 01.cbz"
        path = f"/comics/{name}"
        snapshot = {
            "target_file_name": name,
            "target_path": path,
            "rename_enabled": True,
            "template_key": "non_standard_file_template",
            "templates": {
                "non_standard_file_template": "{Series} ({Year}) {Type} {Volume:02d} - {Title}"
            },
            "issue": {"title": title, "issue_number_text": "1"},
        }
        root = await db.scalar(select(LibraryRoot).where(LibraryRoot.path == "/comics"))
        if root is None:
            root = LibraryRoot(name="Library", path="/comics")
            db.add(root)
            await db.flush()
        db.add(
            LibraryFile(
                library_root_id=root.id,
                issue_id=issue.id,
                file_path=path,
                file_name=name,
                file_size=12,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
                naming_snapshot=snapshot,
            )
        )
        await db.flush()
    return series, issue


def source(label, cv=1123, *, comic=None, metron=None, path="/incoming"):
    name = f"Harbor (2020) {label}.cbz"
    info = {}
    for key, text in (("filename", name), ("ComicInfo.xml", comic), ("MetronInfo.xml", metron)):
        if text:
            add_facts(info, key, publication_hint(text, label=key != "filename").facts)
    return ImportedFile(
        file_name=name,
        file_path=f"{path}/{name}",
        comicvine_issue_id=cv,
        parsed_issue_number=1,
        issue_number_raw="1",
        parsed_series="Harbor",
        parsed_year=2020,
        diagnostics={
            "source_metadata": info,
            "metadata_signals": {"comicvine_issue_id": "mylar3", "comicvine_series_id": "mylar3"},
            "source_issue_type": (publication_hint(name).issue_type or IssueType.ISSUE).value,
            "comicvine_series_id": cv - 1000 if cv else None,
        },
    )


def evaluate(parent, row, index):
    return _evaluate_file_match_candidate(
        imp_series=parent,
        imp_file=row,
        target_index=index,
        target_series=index.existing_series,
        file_metadata=source_metadata_for_import_file(parent, row),
        semantic_match_engine=SemanticMatchEngine(policy=ImportPolicy()),
        build_import_metadata_conflict=build_import_metadata_conflict,
        series_high_confidence=True,
    )


async def match(db, series, row, paged=True):
    parent = ImportedSeries(
        raw_series_name="Harbor", cv_id=series.comicvine_id, series_id=series.id
    )
    if paged:
        index = await _load_existing_series_page_target_index(db, parent, [row])
    else:
        index = await load_file_match_target_index(
            db, parent, duplicate_series=True, metadata_provider=None
        )
    return evaluate(parent, row, index)


@pytest.mark.parametrize("paged", [True, False])
@pytest.mark.parametrize("kind,other", [("hc", "tpb"), ("tpb", "hc")])
async def test_independent_ownership_and_no_wrong_binding_shortcut(db_session, paged, kind, other):
    first, owned = await book(db_session, kind, owned=True)
    second, wanted = await book(db_session, other, 124)
    for series, target, status in [
        (first, owned, ImportedFileStatus.ALREADY_OWNED),
        (second, wanted, ImportedFileStatus.MATCHED),
    ]:
        row = source(target.issue_type.value + " 01", target.comicvine_id)
        candidate, conflict = await match(db_session, series, row, paged)
        assert conflict is None
        apply_matched_file_outcome(
            row,
            ImportedSeries(raw_series_name="Harbor"),
            candidate,
            duplicate_series=True,
            duplicate_target_state=duplicate_target_state,
        )
        assert (row.matched_issue_id, row.status) == (target.id, status)
    wrong = source(other + " 01", owned.comicvine_id)
    candidate, conflict = await match(db_session, first, wrong, paged)
    assert candidate is None
    assert conflict["conflict_type"] == "edition_binding_conflict"
    apply_unmatched_file_outcome(
        wrong,
        ImportedSeries(raw_series_name="Harbor"),
        duplicate_series=True,
        duplicate_merge_profile=build_duplicate_merge_profile(
            first, [(owned, True)], incoming_file_count=1
        ),
        metadata_conflict=conflict,
    )
    assert wrong.status == ImportedFileStatus.NO_MATCH
    assert not wrong.include_in_import and wrong.matched_issue_id is None
    detail = _build_import_review_file_detail_row(wrong, {})
    assert "Hardcover and paperback" in detail["catalog_issue_notice"]


async def test_both_bindings_can_be_owned_without_sharing_an_import_target(db_session):
    hc, hardcover = await book(db_session, "hc", owned=True)
    tpb, paperback = await book(db_session, "tpb", 124, owned=True)
    owners = set()
    for series, issue in [(hc, hardcover), (tpb, paperback)]:
        row = source(issue.issue_type.value + " 01", issue.comicvine_id)
        candidate, conflict = await match(db_session, series, row)
        assert conflict is None
        apply_matched_file_outcome(
            row,
            ImportedSeries(raw_series_name="Harbor"),
            candidate,
            duplicate_series=True,
            duplicate_target_state=duplicate_target_state,
        )
        assert row.status == ImportedFileStatus.ALREADY_OWNED
        assert row.matched_issue_id == issue.id
        owners.add(row.matched_issue_id)
    assert len(owners) == 2


async def test_unknown_binding_needs_verified_book_not_just_number(db_session):
    series, issue = await book(db_session, "volume")
    issue.comicvine_id = None
    await db_session.flush()
    candidate, conflict = await match(db_session, series, source("Vol 01", None))
    assert not candidate and conflict["conflict_type"] == "edition_unverified"


async def test_unknown_binding_does_not_choose_between_two_books_by_number(db_session):
    first, issue = await book(db_session)
    row = source("Vol 01", None)
    candidate, _ = await match(db_session, first, row)
    assert candidate.matched_issue_id == issue.id
    await book(db_session, "tpb", 124)
    candidate, conflict = await match(db_session, first, row)
    assert candidate is None and conflict["conflict_type"] == "edition_ambiguous"
    candidate, _ = await match(db_session, first, source("Vol 01"))
    assert candidate.matched_issue_id == issue.id


async def test_issue_specific_binding_beats_series_and_legacy_type(db_session):
    series, issue = await book(db_session, "hc")
    db_session.add(
        IssueEdition(issue_id=issue.id, edition_key="library", edition_format="Trade Paperback")
    )
    await db_session.flush()
    assert (await match(db_session, series, source("TPB 01")))[0] is not None
    assert (await match(db_session, series, source("HC 01")))[0] is None


@pytest.mark.parametrize("label", ["SC", "Paperback"])
async def test_unspecified_paperback_cannot_prove_ownership_of_a_trade(db_session, label):
    series, _ = await book(db_session, "tpb", owned=True)
    candidate, conflict = await match(db_session, series, source("Vol 01", None, comic=label))
    assert candidate is None
    assert conflict["conflict_type"] == "edition_ambiguous"


@pytest.mark.parametrize(
    "label,title",
    [
        ("TPB 01 - HC - TPB", "HC/TPB"),
        ("TPB 01 - TPB - HC", "TPB/HC"),
        ("Vol 01 - Volume 2", "Volume 2"),
    ],
)
async def test_recognized_template_does_not_confuse_title_and_edition(db_session, label, title):
    row = source(label, path="/comics")
    series, _ = await book(db_session, "volume", title=title, owned=True, filename=row.file_name)
    assert (await match(db_session, series, row))[0] is not None
    candidate, conflict = await match(db_session, series, source(label))
    assert candidate is None and conflict["conflict_type"].startswith("edition_")


@pytest.mark.parametrize(
    "comic,metron", [("Trade Paperback", "TPB"), ("HC", "TPB"), ("TPB", None), (None, "TPB")]
)
async def test_embedded_contradiction_blocks_exact_provider_ids(db_session, comic, metron):
    row = source("HC 01 - HC", comic=comic, metron=metron, path="/comics")
    series, _ = await book(db_session, title="HC", owned=True, filename=row.file_name)
    db_session.add(
        SeriesExternalIdentity(
            series_id=series.id,
            identity_namespace=IdentityNamespace.GCD,
            external_id="23",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
    )
    await db_session.flush()
    row.diagnostics["source_metadata"]["metron_import"] = {
        "primary_source": "gcd",
        "series_sidecar": {"problems": []},
        "identities": [
            {"namespace": "gcd", "kind": "series", "id": "23"},
            {"namespace": "comicvine", "kind": "series", "id": "123"},
            {"namespace": "comicvine", "kind": "issue", "id": "1123"},
        ],
    }
    parent = ImportedSeries(
        raw_series_name="Harbor", series_id=series.id, cv_id=123, cv_match_method="gcd_id"
    )
    index = await _load_existing_series_page_target_index(db_session, parent, [row])
    candidate, conflict = evaluate(parent, row, index)
    assert not candidate and conflict["conflict_type"] == "edition_binding_conflict"


async def test_no_binding_required_for_ordinary_numbered_issue(db_session):
    series, issue = await book(db_session, "issue")
    issue.comicvine_id = None
    await db_session.flush()
    candidate, _ = await match(db_session, series, source("#001", None))
    assert candidate.matched_issue_id == issue.id


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("titles", [True, False])
async def test_catalog_does_not_use_last_same_number_edition(db_session, reverse, titles):
    from unittest.mock import AsyncMock

    from pullbox.providers.base import IssueSummary

    parent = ImportedSeries(
        raw_series_name="Harbor",
        cv_title="Harbor",
        cv_id=123,
        diagnostics={"source_issue_type": "volume"},
    )
    summaries = [
        IssueSummary(str(n), 1, label if titles else None, None, None, kind)
        for n, label, kind in [(1123, "HC", "hc"), (1124, "TPB", "tpb")]
    ]
    provider = AsyncMock()
    provider.get_issues_for_series.return_value = (
        list(reversed(summaries)) if reverse else summaries
    )
    index = await load_file_match_target_index(
        db_session, parent, duplicate_series=False, metadata_provider=provider
    )
    candidate, conflict = evaluate(parent, source("Vol 01", None), index)
    assert candidate is None and conflict["conflict_type"] == "edition_ambiguous"
    for label, expected in [("HC", 1123), ("TPB", 1124)]:
        candidate, conflict = evaluate(parent, source(label + " 01", None), index)
        assert not conflict and candidate.matched_issue_cv_id == expected
    assert evaluate(parent, source("TPB 01", 1123), index)[0] is None
    unnumbered = source("Harbor", None)
    unnumbered.parsed_issue_number = unnumbered.issue_number_raw = None
    candidate, conflict = evaluate(parent, unnumbered, index)
    assert not candidate and conflict["conflict_type"] == "edition_ambiguous"


async def test_missing_explicit_edition_does_not_fall_back_to_only_owned_book(db_session):
    series, owned = await book(db_session, "hc", owned=True)
    row = source("TPB 01", 1124)
    candidate, conflict = await match(db_session, series, row)
    assert not candidate
    apply_unmatched_file_outcome(
        row,
        ImportedSeries(raw_series_name="Harbor"),
        duplicate_series=True,
        duplicate_merge_profile=build_duplicate_merge_profile(
            series, [(owned, True)], incoming_file_count=1
        ),
        metadata_conflict=conflict,
    )
    assert row.status == ImportedFileStatus.NO_MATCH
    assert row.matched_issue_id is None


async def test_verified_issue_observations_follow_current_identity_revision(db_session):
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.providers.metadata.locg import Publication
    from pullbox.services.publication_classification import record_locg_issue

    series, issue = await book(db_session, "hc")
    link = IssueExternalIdentity(
        issue_id=issue.id,
        identity_namespace=IdentityNamespace.LOCG,
        external_id="702",
        verification_state=IdentityVerificationState.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )
    db_session.add(link)
    await db_session.flush()
    await record_locg_issue(db_session, link, Publication(id=702, title="Harbor Book One TPB"))
    assert (await match(db_session, series, source("TPB 01")))[0]
    assert (await match(db_session, series, source("HC 01")))[0] is None
    assert (await match(db_session, series, source("Book Two TPB")))[1][
        "conflict_type"
    ] == "edition_volume_conflict"
    link.revision += 1
    await db_session.flush()
    assert (await match(db_session, series, source("HC 01")))[0]
