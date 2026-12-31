"""Keep verified file projections separate from the shared series record."""

import os
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.publisher import Imprint, Publisher
from pullbox.models.series import SeriesType
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import (
    inspect_issue_sync,
    pair_review_reason,
    safe_sync_correction,
)
from pullbox.services.publication_classification import _record
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.api.test_series_title_sync import EXACT, SERIES, titled_copy
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytest_plugins = ["conftest_security"]


async def set_parent(session, sid, iid, name, *, brands=(), imprint=None, kind="standard"):
    publisher = Publisher(name=name)
    session.add(publisher)
    if brands or imprint:
        session.add(
            SeriesExternalIdentity(
                series_id=sid,
                external_id="99",
                identity_namespace="gcd",
                verification_state="verified",
                evidence_kind="provider_result",
            )
        )
    await session.flush()
    row = await session.get(Series, sid)
    row.publisher_id = publisher.id
    row.series_type = SeriesType(kind)
    if imprint:
        mark = Imprint(name=imprint, publisher_id=publisher.id)
        session.add(mark)
        await session.flush()
        row.imprint_id = mark.id
    await session.flush()
    parent = (await issue_editor_state(session, iid)).series
    baseline = parent.baseline
    fields = {"publisher", "title", "series_type", "imprint"}
    origins = [o for o in baseline.origins if o.field not in fields]
    for field in sorted(fields):
        if not getattr(parent.values, field):
            continue
        relationship = field == "publisher" and (brands or imprint)
        origins.append(
            FieldOrigin(
                field=field,
                domain=field_domain(baseline.entity_kind, field),
                observed_at=datetime.now(UTC),
                source=MetadataSource.GCD_LOCAL if relationship else None,
                publisher_brands=brands if relationship else (),
            )
        )
    updated = baseline.model_copy(
        update={"values": parent.values, "identities": parent.identities, "origins": tuple(origins)}
    )
    await save_metadata_baselines(
        session, [MetadataBaselineWrite(sid, updated, parent.baseline_revision)]
    )


@pytest.mark.parametrize(
    ("old", "current", "publisher", "short", "kind", "safe"),
    [
        ("Black, White", "Marvel: Black, White", "Marvel Comics", "Marvel", "standard", True),
        ("Resources - Volume", "Resources", "Action Lab Comics", "Action Lab", "volume", True),
        ("Resources - Volume", "Resources", "Action Lab Comics", "Action Lab", "standard", False),
        ("Black, White", "Other: Black, White", "Marvel Comics", "Marvel", "standard", False),
    ],
)
async def test_import_labels_need_matching_context(
    sec_db, tmp_path, refresh, old, current, publisher, short, kind, safe
):
    async with titled_copy(
        sec_db, tmp_path, old, current, EXACT, f"<Publisher>{short}</Publisher>"
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            await set_parent(session, sid, iid, publisher, kind=kind)
        before = path.read_bytes()
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair.title_from_import == safe
            assert bool(pair.preview.conflicts) != safe
        if not safe:
            assert path.read_bytes() == before
            return
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Series") == mi.findtext("Series/Name") == current
            assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == publisher
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("case", ["missing_issue_marker", "modified_archive"])
async def test_publisher_prefix_requires_exact_unchanged_import(sec_db, tmp_path, case):
    markers = SERIES if case == "missing_issue_marker" else EXACT
    async with titled_copy(
        sec_db, tmp_path, "Example", "Marvel: Example", markers, "<Publisher>Marvel</Publisher>"
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            await set_parent(session, sid, iid, "Marvel Comics")
        if case == "modified_archive":
            info = path.stat()
            with ZipFile(path) as archive:
                xml = archive.read("ComicInfo.xml")
            with ZipFile(path, "w") as archive:
                archive.writestr("page.jpg", b"page edits")
                archive.writestr("ComicInfo.xml", xml)
            assert path.stat().st_size == info.st_size
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert {c.key for c in pair.preview.conflicts} == {"series.title", "series.publisher"}
            assert not pair.title_from_import


@pytest.mark.parametrize(
    ("publisher", "label", "imprint", "brands", "safe"),
    [
        ("BOOM! Studios", "Archaia", "Archaia", (), True),
        ("IDW Publishing", "Top Shelf", "Top Shelf Productions", (), True),
        ("Storm King Productions", "Storm King Comics", None, ("Storm King Comics",), True),
        ("BOOM! Studios", "Archaia", None, (), False),
        ("Storm King Productions", "Storm King Comics", None, ("Unknown",), False),
        ("Image Comics", "Skybound", None, (), False),
    ],
)
async def test_publisher_relationship_requires_saved_evidence(
    sec_db, tmp_path, refresh, publisher, label, imprint, brands, safe
):
    async with titled_copy(
        sec_db, tmp_path, "Example", "Example", EXACT, f"<Publisher>{label}</Publisher>"
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            await set_parent(session, sid, iid, publisher, brands=brands, imprint=imprint)
        before = path.read_bytes()
        async with sec_db() as session:
            preview = await inspect_issue_sync(session, iid)
            assert bool(preview.preview.conflicts) != safe
        if not safe:
            assert path.read_bytes() == before
            return
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Publisher") == publisher
            assert (
                fromstring(archive.read("MetronInfo.xml")).findtext("Publisher/Name") == publisher
            )
        async with sec_db() as session:
            parent = (await issue_editor_state(session, iid)).series
            assert parent.values.imprint == imprint
            origin = next(o for o in parent.baseline.origins if o.field == "publisher")
            assert origin.publisher_brands == brands
            assert origin.source == MetadataSource.GCD_LOCAL and not origin.user_override
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("case", ["publisher_id", "different_imprint"])
async def test_saved_relationship_never_reassigns_an_id_or_another_imprint(sec_db, tmp_path, case):
    async with legacy_copy(sec_db, tmp_path, count=2) as (path, sid, iid):
        async with sec_db.begin() as session:
            await set_parent(session, sid, iid, "BOOM! Studios", imprint="Archaia")
        async with sec_db() as session:
            plan = await prepare_file_metadata(session, iid)
        attribute = ' id="123"' if case == "publisher_id" else ""
        imprint = "<Imprint>Other</Imprint>" if case == "different_imprint" else ""
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Series>Example</Series><Notes>{EXACT}</Notes><Publisher>Archaia</Publisher>{imprint}",
            mi_extra=f"<Publisher{attribute}><Name>Archaia</Name>{imprint}</Publisher>",
        )
        before = path.read_bytes()
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert "series.publisher" in {c.key for c in pair.preview.conflicts}
            assert "series.publisher" not in pair.comicinfo_corrections
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("ci", "mi", "kind", "publishing", "binding", "expected"),
    [
        ("One Shot", "One-Shot", "standard", "One-Shot", None, "One-Shot"),
        ("Limited Series", "Single Issue", "standard", "Limited Series", None, "Limited Series"),
        ("TPB", "Trade Paperback", "volume", None, "Softcover", "Trade Paperback"),
        ("TPB", "Trade Paperback", "volume", None, "Hardcover", None),
        ("One Shot", "One-Shot", "standard", "Limited Series", None, None),
    ],
)
async def test_verified_publication_format_does_not_reclassify_the_series(
    sec_db, tmp_path, refresh, ci, mi, kind, publishing, binding, expected
):
    count = 1 if publishing == "One-Shot" else 2
    async with legacy_copy(sec_db, tmp_path, count=count, number="1") as (path, sid, iid):
        async with sec_db.begin() as session:
            (await session.get(Series, sid)).series_type = SeriesType(kind)
            (await session.get(Series, sid)).issue_count = count
            link = await session.scalar(
                select(SeriesExternalIdentity).where(
                    SeriesExternalIdentity.series_id == sid,
                    SeriesExternalIdentity.identity_namespace == "metron",
                )
            )
            await _record(
                session,
                link,
                MetadataSource.METRON_API,
                publishing=publishing,
                binding=binding,
                publication="Collected Edition" if binding else "Single Issue",
            )
        async with sec_db() as session:
            plan = await prepare_file_metadata(session, iid)
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            number="1",
            ci_extra=f"<Series>Example</Series><Format>{ci}</Format><Count>{count}</Count><Notes>{EXACT}</Notes>",
            series_extra=f"<SortName>Example</SortName><Format>{mi}</Format><StartYear>1992</StartYear><IssueCount>{count}</IssueCount>",
            extra_ids='<ID source="Comic Vine">400</ID>',
        )
        before = path.read_bytes()
        async with sec_db() as session:
            for plan in (
                await inspect_issue_sync(session, iid),
                await prepare_file_metadata(session, iid, automatic_pair=True),
            ):
                if not expected:
                    assert [row.key for row in plan.preview.conflicts] == ["series.series_type"]
                    continue
                assert not plan.preview.conflicts
                assert not pair_review_reason(plan), [
                    c.field for c in plan.preview.changes if not safe_sync_correction(plan, c)
                ]
        if not expected:
            assert path.read_bytes() == before
            return
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Format") == expected
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Series/Format") == expected
        async with sec_db() as session:
            assert (await session.get(Series, sid)).series_type == kind
            assert (await session.get(Issue, iid)).series_id == sid
            again = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert again.preview.unchanged and not again.preview.conflicts
        second = await refresh(sid)
        assert second["counts"] == {"current": 1}, second["targets"]
