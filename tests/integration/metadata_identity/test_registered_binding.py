"""Reconcile stale XML bindings only for exact, unchanged library editions."""

import hashlib
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import delete, select

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.models.config import SystemConfig
from pullbox.models.issue import IssueType
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import (
    inspect_issue_sync,
    pair_review_reason,
    safe_sync_correction,
)
from pullbox.services.publication_classification import _record
from pullbox.services.series_rescan_registration import apply_rescan_match
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned, _plan


async def _book(session, tmp_path, case="verified"):
    root, series, issue, folder = await _catalog(session, tmp_path)
    reverse = case == "reverse"
    series.series_type = SeriesType.TPB if reverse else SeriesType.HARDCOVER
    series.binding = "trade paperback" if reverse else "hardcover"
    issue.issue_type = IssueType.TPB if reverse else IssueType.HC
    kind = MetadataEntityKind.SERIES
    ref = ExternalIdentityRef(IdentityNamespace.METRON, kind, "21")
    identities = (ref,)
    if case == "locg":
        ref = ExternalIdentityRef(IdentityNamespace.LOCG, kind, "241")
        identities += (ref,)
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=ref.namespace,
                external_id=ref.external_id,
                verification_state="verified",
                evidence_kind="provider_result",
            )
        )
    origin = FieldOrigin(
        field="binding",
        domain=field_domain(kind, "binding"),
        source=None if case in {"locked", "legacy", "locg"} else MetadataSource.METRON_API,
        provider_managed=case == "locg",
        copied_from="locg" if case == "locg" else None,
        user_override=case == "locked",
        observed_at=datetime.now(UTC),
    )
    snap = MetadataSnapshot(
        entity_kind=kind,
        identities=identities,
        values=MetadataValues(binding=series.binding, series_type=series.series_type),
        origins=(origin,),
    )
    await session.flush()
    await save_metadata_baselines(session, [MetadataBaselineWrite(series.id, snap)])
    ids = '<IDS><ID source="Metron" primary="true">101</ID></IDS>'
    if case == "missing":
        ids = ""
    if case == "wrong":
        ids = ids.replace("101", "102")
    isbn = "<GTIN>9780140328721</GTIN>" if case == "identifier" else ""
    fmt = "Hardcover" if case in {"reverse", "split"} else "Trade Paperback"
    ci = "Hardcover" if reverse else "TPB"
    filename = "TPB" if case in {"reverse", "other_binding"} else "HC"
    if case == "filename_isbn":
        filename += " ISBN 9780140328721"
    # Keep other library fields aligned when testing the entire issue projection.
    ci_dates = mi_dates = mi_series = ""
    if case == "paired":
        ci_dates = "<Count>0</Count><Year>2026</Year><Month>1</Month><Day>1</Day>"
        mi_dates = "<CoverDate>2026-01-01</CoverDate>"
        mi_series = "<SortName>Harbor Lights</SortName><StartYear>2024</StartYear>"
    path = _comic(
        folder,
        f"Harbor Lights {filename} 003.cbz",
        ci=(
            f"<Series>Harbor Lights</Series><Number>3</Number><Format>{ci}</Format>"
            f"<PageCount>2</PageCount>{isbn}{ci_dates}"
        ),
        mi=(
            f'{ids}<Series id="21"><Name>Harbor Lights</Name><Format>{fmt}</Format>'
            f"{mi_series}</Series><Number>3</Number><PageCount>2</PageCount>{mi_dates}"
        ),
    )
    file = _owned(root, issue, path)
    file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    if case == "changed":
        file.file_hash = "0" * 64
    if case == "referenced":
        file.storage_mode = LibraryFileStorageMode.REFERENCED
    session.add_all(
        [file, SystemConfig(key="metadata_sync_comics", value="true", value_type="bool")]
    )
    await session.commit()
    return series, issue, file, path


@pytest.mark.parametrize(
    ("kind", "case", "expected"),
    [
        ("omnibus", "verified", "Omnibus"),
        ("omnibus", "unverified", None),
        ("omnibus", "changed", None),
        ("omnibus", "wrong_edition", None),
        ("omnibus", "locked", None),
        ("volume", "file_only", "Trade Paperback"),
        ("volume", "changed", None),
        ("volume", "missing_id", None),
        ("volume", "hardcover", None),
        ("volume", "other_issue_binding", None),
        ("volume", "wrong_filename", None),
        ("volume", "file_hardcover", "Hardcover"),
        ("volume", "locked", None),
    ],
)
async def test_registered_collection_format_is_not_a_series_edit(
    identity_probe_db, tmp_path, kind, case, expected
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path, IdentityNamespace.COMICVINE)
        series.comicvine_id = 21
        issue.comicvine_id = 101
        series.series_type = SeriesType(kind)
        issue.issue_type = (
            IssueType.HC if kind == "omnibus" or case == "other_issue_binding" else IssueType.VOLUME
        )
        if (kind == "omnibus" and case != "unverified") or case == "hardcover":
            link = await session.scalar(
                select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == series.id)
            )
            await _record(
                session,
                link,
                MetadataSource.COMICVINE_LOCAL,
                title="Harbor Lights" if case == "wrong_edition" else "Harbor Lights Omnibus",
                publication="Collected Edition",
                binding="Hardcover",
            )
        if case == "locked":
            parent = MetadataEntityKind.SERIES
            lock = FieldOrigin(
                field="series_type",
                domain=field_domain(parent, "series_type"),
                observed_at=datetime.now(UTC),
                user_override=True,
            )
            snap = MetadataSnapshot(
                identities=(ExternalIdentityRef(IdentityNamespace.COMICVINE, parent, "21"),),
                entity_kind=parent,
                values=MetadataValues(series_type=kind),
                origins=(lock,),
            )
            await save_metadata_baselines(session, [MetadataBaselineWrite(series.id, snap)])
        marker = "" if case == "missing_id" else " [cv_issue_id:101]"
        fmt = "Hardcover" if case == "file_hardcover" else "Trade Paper Back"
        path = _comic(
            folder,
            "Harbor Lights HC 003.cbz" if case == "wrong_filename" else "Harbor Lights 003.cbz",
            ci=(
                "<Series>Harbor Lights</Series><Number>3</Number><PageCount>2</PageCount>"
                f"<Notes>[cv_vol_id:21]{marker}</Notes><Format>{fmt}</Format>"
            ),
        )
        file = _owned(root, issue, path)
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        if case == "changed":
            file.file_hash = "0" * 64
        session.add_all(
            [file, SystemConfig(key="metadata_sync_comics", value="true", value_type="bool")]
        )
        await session.commit()
        original = path.read_bytes()
        iid = issue.id
        auto = await prepare_file_metadata(
            session, iid, automatic_pair=True, check_catalog_count=True
        )
        for plan in (auto, await inspect_issue_sync(session, iid)):
            assert any(c.key == "series.series_type" for c in plan.preview.conflicts) == (
                expected is None
            )
        assert path.read_bytes() == original
        if not expected:
            return
        assert not pair_review_reason(auto), auto.preview.changes
    await write_file_metadata(
        factory,
        iid,
        auto.preview.review_key,
        uuid4(),
        check_control=no_control,
        progress=no_progress,
        limit=10000000,
        automatic_pair=True,
    )
    with ZipFile(path) as cbz:
        assert fromstring(cbz.read("ComicInfo.xml")).findtext("Format") == expected
        assert fromstring(cbz.read("MetronInfo.xml")).findtext("Series/Format") == expected
        assert cbz.read("1.jpg") == b"cover" and cbz.read("2.jpg") == b"interior"
    async with factory() as session:
        again = await prepare_file_metadata(session, iid, automatic_pair=True)
        assert again.preview.unchanged and not again.preview.conflicts
        assert again.target.binding.metadata.series.values.series_type == kind
        assert again.target.binding.metadata.series.values.binding is None


async def test_rescan_recognizes_but_never_rewrites_verified_binding(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, _, file, path = await _book(session, tmp_path)
        before = path.read_bytes(), path.stat().st_mtime_ns
        item = await _plan(session, series)
        assert item["outcome"] == "register", item["reason"]
        assert (await apply_rescan_match(session, series.id, item))[0] == "unchanged"
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        file.file_hash = "f" * 64
        await session.flush()
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"


async def test_verified_binding_source_must_still_be_linked(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, _, _, _ = await _book(session, tmp_path, "locg")
        item = await _plan(session, series)
        assert item["outcome"] == "register", item["reason"]
        await session.execute(
            delete(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG
            )
        )
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"
        assert (await _plan(session, series))["outcome"] == "review"


@pytest.mark.parametrize(
    "case",
    [
        "locked",
        "legacy",
        "missing",
        "wrong",
        "split",
        "identifier",
        "changed",
        "referenced",
        "other_binding",
        "filename_isbn",
    ],
)
async def test_no_binding_repair_without_unambiguous_proof(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, issue, _, _ = await _book(session, tmp_path, case)
        assert (await _plan(session, series))["outcome"] == "review"
        if case not in {"wrong", "referenced", "missing"}:
            prepared = await prepare_file_metadata(
                session, issue.id, propagation_fields=frozenset({"format"})
            )
            assert any(
                not safe_sync_correction(prepared, c)
                for c in prepared.preview.changes
                if "Format" in c.field
            )


@pytest.mark.parametrize(
    ("case", "label"), [("verified", "Hardcover"), ("reverse", "Trade Paperback")]
)
async def test_binding_sync_updates_only_the_verified_formats(
    identity_probe_db, tmp_path, case, label
):
    _, factory, _ = identity_probe_db
    fields = frozenset({"format"})
    async with factory() as session:
        series, issue, file, path = await _book(session, tmp_path, case)
        iid = issue.id
        assert (await _plan(session, series))["outcome"] == "register"
        prepared = await prepare_file_metadata(session, iid, propagation_fields=fields)
        assert {c.field for c in prepared.preview.changes} == {
            "ComicInfo/Format[1]",
            "MetronInfo/Series[1]/Format[1]",
        }
        assert all(safe_sync_correction(prepared, c) for c in prepared.preview.changes)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == file.file_hash
        pair = await prepare_file_metadata(session, iid, automatic_pair=True)
        assert "series.series_type" not in {c.key for c in pair.preview.conflicts}
    await write_file_metadata(
        factory,
        iid,
        prepared.preview.review_key,
        uuid4(),
        check_control=no_control,
        progress=no_progress,
        limit=10000000,
        propagation_fields=fields,
        series_sync=True,
    )
    with ZipFile(path) as cbz:
        assert fromstring(cbz.read("ComicInfo.xml")).findtext("Format") == label
        assert fromstring(cbz.read("MetronInfo.xml")).findtext("Series/Format") == label
        assert cbz.read("1.jpg") == b"cover" and cbz.read("2.jpg") == b"interior"


async def test_issue_sync_corrects_both_labels(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, issue, _, path = await _book(session, tmp_path, "paired")
        prepared = await prepare_file_metadata(
            session, issue.id, automatic_pair=True, check_catalog_count=True
        )
        assert not pair_review_reason(prepared), prepared.preview.changes
    await write_file_metadata(
        factory,
        issue.id,
        prepared.preview.review_key,
        uuid4(),
        check_control=no_control,
        progress=no_progress,
        limit=10000000,
        automatic_pair=True,
    )
    with ZipFile(path) as cbz:
        assert fromstring(cbz.read("ComicInfo.xml")).findtext("Format") == "Hardcover"
        assert fromstring(cbz.read("MetronInfo.xml")).findtext("Series/Format") == "Hardcover"
        assert cbz.read("1.jpg") == b"cover" and cbz.read("2.jpg") == b"interior"


async def test_changed_checksum_revokes_binding_write(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    fields = frozenset({"format"})
    async with factory() as session:
        _, issue, file, path = await _book(session, tmp_path)
        before = path.read_bytes()
        prepared = await prepare_file_metadata(session, issue.id, propagation_fields=fields)
        assert prepared.binding_proof
        file.file_hash = "0" * 64
        await session.commit()
    with pytest.raises(ArchivePublicationError, match="approval_changed"):
        await write_file_metadata(
            factory,
            issue.id,
            prepared.preview.review_key,
            uuid4(),
            check_control=no_control,
            progress=no_progress,
            limit=10000000,
            propagation_fields=fields,
            series_sync=True,
        )
    assert path.read_bytes() == before
