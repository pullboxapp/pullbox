"""Single-issue enrichment is atomic and leaves real files and reader state untouched."""

import asyncio
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, LibraryFile, User
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode, LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.reader import IssueReaderState
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_sources import MetadataFetch, SourceCapability, SourceStatus
from pullbox.services.issue_metadata_links import read_issue_links
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_credits import read_issue_credits
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.unit.test_metadata_discovery import registration, runtime
from tests.unit.test_metadata_source_reads import ReadAdapter


class IssueAdapter(ReadAdapter):
    def __init__(self, data, *, session=None, wait=None, status=SourceStatus.OK):
        super().__init__(wait=wait)
        self.source = data.source
        self.data = data
        self.session = session
        self.status = status

    async def issue(self, external_id, *, validator=None):
        assert self.session is None or not self.session.in_transaction()
        self.calls.append(("issue", external_id))
        self.started.set()
        if self.wait:
            await self.wait.wait()
        if self.status is SourceStatus.TIMEOUT:
            raise TimeoutError
        if self.status in (SourceStatus.UNAVAILABLE, SourceStatus.INVALID_CONFIG):
            raise MetadataSourceError(self.status)
        return MetadataFetch(
            status=self.status, data=self.data if self.status is SourceStatus.OK else None
        )


def reader(*adapters, gcd_api_enabled=False):
    return MetadataSourceRegistry(
        [runtime(item.data.source, revision=1) for item in adapters],
        gcd_api_enabled=gcd_api_enabled,
        factories={
            item.data.source: registration(item, capabilities=list(SourceCapability))
            for item in adapters
        },
    )


async def test_issue_publication_details_persist_without_importing_personal_or_edition_fields(
    identity_probe_db,
):
    from pullbox.schemas.metadata_sources import EditionChoices
    from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
    from tests.unit.test_metadata_source_reads import issue_row

    _, factory, _ = identity_probe_db
    sid, iid, _ = await seed(factory)
    async with factory.begin() as db:
        for key, model, pk, external in [
            ("series_id", SeriesExternalIdentity, sid, "200"),
            ("issue_id", IssueExternalIdentity, iid, "501"),
        ]:
            db.add(
                model(
                    **{key: pk},
                    identity_namespace=Namespace.GCD,
                    external_id=external,
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    profile = issue_row(
        source=Source.GCD_LOCAL,
        identity_namespace=Namespace.GCD,
        external_id="501",
        series_external_id="200",
        issue_number_text="1",
        issue_number_key="1",
        publication_date_choice="December 2009",
        page_count_choice="31.5?",
        indicia_publisher="Print House",
        cover_brands=("Skyline",),
        publication_frequency="once a month",
        notes_choice="Provider notes",
        keyword_choices=("mystery", "blue, gray"),
        edition_choices=EditionChoices(upc="75960621641300111", prices="4.99 USD"),
    )
    for _ in range(2):
        async with factory() as db:
            await refresh_issue_from_sources(
                db, iid, gcd_api_enabled=False, registry=reader(IssueAdapter(profile))
            )
            await db.commit()
        async with factory() as db:
            issue = (await read_series_refresh_state(db, sid)).issues[0]
            assert issue.values.publication_date == "December 2009"
            assert str(issue.values.page_count) == "31.5?"
            assert issue.values.indicia_publisher == "Print House"
            assert issue.values.cover_brands == ("Skyline",)
            assert issue.values.publication_frequency == "Monthly"
            assert issue.baseline.values.publication_frequency == "Monthly"
            assert profile.publication_frequency == "once a month"
            assert issue.values.keywords == ("Mystery", "Blue, gray")
            assert not issue.values.notes and not issue.values.prices and not issue.values.upc
            origins = {o.field: o for o in issue.baseline.origins}
            assert origins["keywords"].managed_source == Source.GCD_LOCAL
            assert origins["publication_frequency"].managed_source == Source.GCD_LOCAL


@pytest.mark.parametrize(
    "problem",
    [
        None,
        "shared",
        "base_only",
        "other_parent",
        "other_number",
        "unrelated",
        "other_upc",
        "no_barcode",
        "sibling",
    ],
)
async def test_metron_variant_cross_reference_requires_independent_gcd_proof(
    identity_probe_db, problem
):
    from pullbox.models import IssueCoverListing
    from pullbox.providers.metadata.metron_normalization import issue_detail
    from pullbox.schemas.metadata_sources import CatalogCover, EditionChoices
    from pullbox.services.metadata_issue_refresh import IssueRefreshConflictError
    from tests.unit.test_metadata_source_reads import issue_row

    _, factory, _ = identity_probe_db
    series_id, issue_id, _ = await seed(factory)
    async with factory.begin() as session:
        for field, model, local, external in [
            ("series_id", SeriesExternalIdentity, series_id, "234549"),
            ("issue_id", IssueExternalIdentity, issue_id, "2819807"),
        ]:
            session.add(
                model(
                    **{field: local},
                    identity_namespace=Namespace.GCD,
                    external_id=external,
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    base = "75960621641300111"
    variant = "75960621641300121"
    metron = issue_detail(
        {
            "id": 100,
            "series": {"id": 42},
            "number": "1",
            "gcd_id": 2825506,
            "upc": base[:12] if problem == "base_only" else base,
            "title": "Duel of Kings",
        }
    )
    covers = [
        CatalogCover(
            external_id="999" if problem == "unrelated" else "2825506",
            name="Cover B",
            category="other",
            barcode=None if problem == "no_barcode" else base if problem == "shared" else variant,
        )
    ]
    if problem == "sibling":
        covers.append(
            CatalogCover(external_id="123", name="Cover C", category="other", barcode=base)
        )
    gcd = issue_row(
        source=Source.GCD_LOCAL,
        identity_namespace=Namespace.GCD,
        series_external_id="9" if problem == "other_parent" else "234549",
        external_id="2819807",
        issue_number_text="1A" if problem == "other_number" else "1",
        issue_number_key="1A" if problem == "other_number" else "1",
        edition_choices=EditionChoices(
            upc=variant if problem == "other_upc" else "759606216413-00111"
        ),
        alternate_covers=tuple(covers),
    )
    registry = reader(IssueAdapter(metron), IssueAdapter(gcd))
    async with factory() as session:
        if problem:
            with pytest.raises(IssueRefreshConflictError, match=r"Metron.*100.*2825506.*2819807"):
                await refresh_issue_from_sources(
                    session, issue_id, gcd_api_enabled=False, registry=registry, series_sync=True
                )
        else:
            from pullbox.services.metadata_catalog_crosswalks import (
                hydrate_metron_catalog_crosswalks,
            )
            from pullbox.services.metadata_refresh_snapshot import fetch_metadata_snapshot
            from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
            from tests.integration.metadata_identity.test_series_adoption import bundle

            before = await read_series_refresh_state(session, series_id, issue_ids=(issue_id,))
            current = before.issues[0]
            await session.rollback()
            cached = await fetch_metadata_snapshot(
                registry,
                Kind.ISSUE,
                current.identities,
                now=datetime.now(UTC),
                current=current.values,
                parent_identities=before.series.identities,
                requested_fields=frozenset({"title"}),
                initial_candidates=[metron],
            )
            assert not cached.candidates[0].cross_identities
            page = bundle(numbers=("1",))
            page.issues[0].cross_identities = metron.cross_identities
            page.issues[0].catalog_upc = base
            (checked,) = await hydrate_metron_catalog_crosswalks(registry, before, (page,))
            assert not checked.issues[0].cross_identities
            assert page.issues[0].cross_identities
            await refresh_issue_from_sources(
                session, issue_id, gcd_api_enabled=False, registry=registry
            )
            assert (await session.get(Issue, issue_id)).title == "Duel of Kings"
            assert await session.scalar(select(IssueCoverListing.external_id)) == "2825506"
        assert {x.external_id for x in metron.cross_identities} == {"2825506"}
        assert set(await session.scalars(select(IssueExternalIdentity.external_id))) == {
            "100",
            "2819807",
        }


async def test_cached_refresh_persists_verified_variants_once_without_ownership(identity_probe_db):
    from pydantic import SecretStr

    from pullbox.models import IssueCoverListing, IssueEdition
    from pullbox.providers.metadata.metron_normalization import issue_detail
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import SourceRuntime

    _, factory, _ = identity_probe_db
    _, issue_id, _ = await seed(factory)
    profile = issue_detail(
        {
            "id": 100,
            "series": {"id": 42},
            "number": "1",
            "variants": [
                {
                    "name": "Cover B",
                    "sku": "B",
                    "price": "4.99",
                    "image": "https://static.metron.cloud/media/variant/b.jpg",
                }
            ],
        }
    )
    adapter = IssueAdapter(profile)
    registry = reader(adapter)
    registry.runtime[profile.source] = SourceRuntime(
        registry.runtime[profile.source].policy, SecretStr("test-source-cache-token")
    )
    registry.read_cache = MetadataReadCache(factory)
    for cache_first in (False, True):
        async with factory() as session:
            await refresh_issue_from_sources(
                session, issue_id, gcd_api_enabled=False, registry=registry, cache_first=cache_first
            )
            await session.commit()
        async with factory() as session:
            listing = (await session.scalars(select(IssueCoverListing))).one()
            assert (listing.name, listing.sku, listing.image_url) == (
                "Cover B",
                "B",
                "https://static.metron.cloud/media/variant/b.jpg",
            )
            assert not await session.scalar(select(func.count()).select_from(IssueEdition))
    assert adapter.calls == [("issue", "100")]


async def test_editor_and_refresh_keep_metron_variants_and_comicvine_art_separate(
    identity_probe_db, monkeypatch
):
    from pydantic import SecretStr

    from pullbox.models import IssueCoverListing, IssueEdition
    from pullbox.providers.metadata import comicvine, comicvine_normalization, metron_normalization
    from pullbox.services import issue_editor_sources
    from pullbox.services.metadata_read_cache import MetadataReadCache
    from pullbox.services.metadata_sources import SourceRuntime

    _, factory, _ = identity_probe_db
    series_id, issue_id, _ = await seed(factory)
    async with factory.begin() as session:
        for field, model, local, external in [
            ("series_id", SeriesExternalIdentity, series_id, "500"),
            ("issue_id", IssueExternalIdentity, issue_id, "700"),
        ]:
            session.add(
                model(
                    **{field: local},
                    identity_namespace=Namespace.COMICVINE,
                    external_id=external,
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    metron = IssueAdapter(
        metron_normalization.issue_detail(
            {
                "id": 100,
                "series": {"id": 42},
                "number": "1",
                "variants": [
                    {
                        "id": 17,
                        "name": "Cover B",
                        "image": "https://static.metron.cloud/media/variant/b.jpg",
                    }
                ],
            }
        )
    )
    cv = IssueAdapter(
        comicvine_normalization.issue(
            Source.COMICVINE_API,
            comicvine._strict_issue_metadata(
                {
                    "id": 700,
                    "volume": {"id": 500},
                    "issue_number": "1",
                    "associated_images": [
                        {
                            "caption": "Cover B",
                            "original_url": "https://comicvine.gamespot.com/b.jpg",
                        }
                    ],
                }
            ),
        )
    )
    adapters = [metron, cv]
    runtimes = [
        SourceRuntime(runtime(a.source, revision=1).policy, SecretStr("test-token"))
        for a in adapters
    ]
    factories = {
        a.source: registration(a, capabilities=[SourceCapability.ISSUE_DETAILS]) for a in adapters
    }

    async def sources(*args, **kwargs):
        return runtimes

    def editor_registry(*args, **kwargs):
        return MetadataSourceRegistry(*args, factories=factories, **kwargs)

    monkeypatch.setattr(issue_editor_sources, "load_source_runtime", sources)
    monkeypatch.setattr(issue_editor_sources, "MetadataSourceRegistry", editor_registry)
    client = editor_registry(runtimes, gcd_api_enabled=False, read_cache=MetadataReadCache(factory))
    for refresh in (False, True):
        async with factory() as session:
            if refresh:
                await refresh_issue_from_sources(
                    session, issue_id, gcd_api_enabled=False, registry=client, cache_first=True
                )
            else:
                await issue_editor_sources.compare_issue_sources(
                    session, issue_id, remote=True, gcd_api_enabled=False
                )
            await session.flush()
            listings = (await session.scalars(select(IssueCoverListing))).all()
            assert {(r.source, r.external_id, r.category, r.name) for r in listings} == {
                ("metron_api", "17", "other", "Cover B"),
                ("comicvine_api", None, "artwork", "Cover B"),
            }
            assert not await session.scalar(select(IssueEdition.id))
            await session.rollback()
    assert cv.calls == [("issue", "700")] and metron.calls == [("issue", "100")]


async def test_issue_refresh_updates_managed_fields_credits_and_keeps_artifacts(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    series_id, issue_id, bundle = await seed(factory, count=2)
    artifact = tmp_path / "kept.cbz"
    artifact.write_bytes(b"unchanged issue archive")
    async with factory.begin() as session:
        root = LibraryRoot(path=str(tmp_path), name="Existing files")
        user = User(username="reader", password_hash="not-a-live-account")
        session.add_all([root, user])
        await session.flush()
        session.add(
            LibraryFile(
                issue_id=issue_id,
                library_root_id=root.id,
                file_path=str(artifact),
                file_name=artifact.name,
                file_format=FileFormat.CBZ,
                file_size=artifact.stat().st_size,
                file_modified_at=datetime.now(UTC),
                storage_mode=LibraryFileStorageMode.REFERENCED,
            )
        )
        session.add(
            IssueReaderState(user_id=user.id, issue_id=issue_id, last_page_index=17, page_count=24)
        )
        (await session.get(Issue, issue_id)).description = "Manual description"
    profile = bundle.issues[0].model_copy(
        update={
            "title": "Refreshed issue title",
            "description": "Provider description",
            "page_count": 48,
            "cover_date": date(2024, 1, 1),
            "credits": (MetadataCredit(name="Jane Writer", role="writer"),),
        }
    )
    async with factory() as session:
        adapter = IssueAdapter(profile, session=session)
        result = await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=reader(adapter)
        )
        assert result.outcomes == []
        await session.commit()
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.title == "Refreshed issue title" and issue.description == "Manual description"
        from pullbox.models.metadata_baseline import MetadataChange

        journal = await session.scalar(
            select(MetadataChange).filter_by(issue_id=issue_id, workflow="refresh")
        )
        choices = {d["field"]: d for d in journal.decisions}
        assert choices["title"]["new_source"] == "metron_api"
        assert choices["title"]["candidates"].keys() == {"metron_api"}
        assert choices["description"]["locked"]
        assert "Manual description" not in str(journal.decisions)
        assert issue.status is IssueStatus.OWNED and issue.manual_skip
        assert issue.series_id == series_id and issue.issue_number_text == "1"
        assert issue.page_count == 48
        assert await session.scalar(select(func.count()).select_from(Issue)) == 2
        other = await session.scalar(select(Issue).where(Issue.id != issue_id))
        assert other.title != "Refreshed issue title"
        file = await session.scalar(select(LibraryFile))
        assert file.issue_id == issue_id and file.file_path == str(artifact)
        assert file.storage_mode is LibraryFileStorageMode.REFERENCED
        assert (await session.scalar(select(IssueReaderState))).last_page_index == 17
        assert (await read_issue_credits(session, [issue_id]))[issue_id] == profile.credits
        saved = await load_metadata_baseline(session, Kind.ISSUE, issue_id)
        assert saved.revision == 2
        assert next(
            item for item in saved.snapshot.origins if item.field == "description"
        ).user_override
    assert artifact.read_bytes() == b"unchanged issue archive"
    assert adapter.calls == [("issue", "100")]


@pytest.mark.parametrize("change", ["edit", "policy", "parent", "baseline"])
async def test_changes_during_provider_io_abort_the_entire_issue_refresh(identity_probe_db, change):
    _, factory, _ = identity_probe_db
    series_id, issue_id, bundle = await seed(factory)
    wait = asyncio.Event()
    async with factory() as session:
        adapter = IssueAdapter(
            bundle.issues[0].model_copy(update={"title": "Stale title", "page_count": 48}),
            session=session,
            wait=wait,
        )
        task = asyncio.create_task(
            refresh_issue_from_sources(
                session, issue_id, gcd_api_enabled=False, registry=reader(adapter)
            )
        )
        try:
            await asyncio.wait_for(adapter.started.wait(), 5)
            async with factory.begin() as writer:
                if change == "edit":
                    (await writer.get(Issue, issue_id)).title = "New manual title"
                elif change == "policy":
                    config = await writer.scalar(
                        select(MetadataSourceConfig).where(
                            MetadataSourceConfig.source == "metron_api"
                        )
                    )
                    config.revision += 1
                elif change == "baseline":
                    from pullbox.models.metadata_baseline import IssueMetadataBaseline

                    (await writer.scalar(select(IssueMetadataBaseline))).revision += 1
                else:
                    claim = await writer.scalar(
                        select(SeriesExternalIdentity).where(
                            SeriesExternalIdentity.series_id == series_id
                        )
                    )
                    claim.revision += 1
            wait.set()
            with pytest.raises(ValueError, match="changed"):
                await task
            # Catching the domain error must not allow partial metadata writes to commit.
            await session.commit()
        finally:
            wait.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.title == ("New manual title" if change == "edit" else "Original issue title")
        assert issue.page_count is None
        saved = await load_metadata_baseline(session, Kind.ISSUE, issue_id)
        assert saved.revision == (2 if change == "baseline" else 1)


@pytest.mark.parametrize("fault", ["timeout", "not_found", "renumber", "parent", "disabled"])
async def test_issue_refresh_never_applies_failed_or_contradictory_metadata(
    identity_probe_db, fault
):
    _, factory, _ = identity_probe_db
    _, issue_id, bundle = await seed(factory)
    profile = bundle.issues[0].model_copy(update={"title": "Must not save", "page_count": 48})
    if fault == "renumber":
        profile.issue_number_text = "2"
    elif fault == "parent":
        profile.series_external_id = "999"
    async with factory() as session:
        status = {"timeout": SourceStatus.TIMEOUT, "not_found": SourceStatus.NOT_FOUND}.get(
            fault, SourceStatus.OK
        )
        adapter = IssueAdapter(profile, status=status)
        registry = reader(adapter)
        if fault == "disabled":
            registry.runtime[profile.source] = runtime(profile.source, enabled=False, revision=1)
        message = {
            "timeout": r"Metron: request timed out; try again in [1-9][0-9]* seconds?\.",
            "not_found": "Metron: linked issue not found; review the provider match",
        }.get(fault)
        with pytest.raises(ValueError, match=message):
            await refresh_issue_from_sources(
                session, issue_id, gcd_api_enabled=False, registry=registry
            )
        await session.commit()
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.title == "Original issue title" and issue.page_count is None
        assert (await load_metadata_baseline(session, Kind.ISSUE, issue_id)).revision == 1


async def seed_gcd_link(factory):
    series_id, issue_id, bundle = await seed(factory)
    async with factory.begin() as session:
        session.add(
            SeriesExternalIdentity(
                series_id=series_id,
                identity_namespace=Namespace.GCD,
                external_id="2999",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        session.add(
            IssueExternalIdentity(
                issue_id=issue_id,
                identity_namespace=Namespace.GCD,
                external_id="9000",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    return issue_id, bundle.issues[0]


@pytest.mark.parametrize(
    "local_status,api_status,expect_local",
    [
        (SourceStatus.NOT_FOUND, SourceStatus.OK, False),
        (SourceStatus.TIMEOUT, SourceStatus.OK, False),
        (SourceStatus.UNAVAILABLE, SourceStatus.OK, False),
        (SourceStatus.INVALID_CONFIG, SourceStatus.OK, False),
        (SourceStatus.UNAVAILABLE, SourceStatus.UNAVAILABLE, False),
        (SourceStatus.UNAVAILABLE, SourceStatus.NOT_FOUND, True),
        (SourceStatus.NOT_FOUND, SourceStatus.NOT_FOUND, True),
    ],
)
async def test_gcd_local_miss_only_clears_for_verified_api_detail(
    identity_probe_db, local_status, api_status, expect_local
):
    _, factory, _ = identity_probe_db
    iid, profile = await seed_gcd_link(factory)

    def adapter(source, status):
        return IssueAdapter(
            profile.model_copy(
                update={
                    "source": source,
                    "identity_namespace": Namespace.GCD,
                    "external_id": "9000",
                    "series_external_id": "2999",
                    "page_count": 64,
                }
            ),
            status=status,
        )

    local = adapter(Source.GCD_LOCAL, local_status)
    api = adapter(Source.GCD_API_V2, api_status)
    waits = {}
    async with factory() as db:
        result = await refresh_issue_from_sources(
            db,
            iid,
            gcd_api_enabled=True,
            series_sync=True,
            registry=reader(IssueAdapter(profile), local, api, gcd_api_enabled=True),
            defer=waits,
        )
        assert set(waits) == ({"gcd_api_v2"} if api_status is SourceStatus.UNAVAILABLE else set())
        assert local.calls == api.calls == [("issue", "9000")]
        assert (Source.GCD_LOCAL in [o.source for o in result.outcomes]) == expect_local
        assert any("GCD Local:" in msg for msg in result.notices) == expect_local


@pytest.mark.parametrize(
    "source,source_label", [(Source.GCD_LOCAL, "GCD Local"), (Source.GCD_API_V2, "GCD API")]
)
async def test_gcd_rating_decisions_follow_exact_label_and_lock(
    identity_probe_db, source, source_label
):
    from pullbox.services.metadata_editor_origins import choice_proof
    from tests.integration.metadata_identity.test_issue_content_rating import (
        read,
        review,
        save_issue_library,
    )

    _, factory, _ = identity_probe_db
    issue_id, profile = await seed_gcd_link(factory)
    label = "Parental Advisory"
    api_enabled = source == Source.GCD_API_V2
    evidence = choice_proof(Kind.ISSUE, issue_id, "content_rating", label, source, "9000", "2999")
    current = await read(factory, issue_id)
    selection = {
        "source": "custom",
        "value": label,
        "protect": False,
        "classification": "Mature",
        "selection": {"source": source, "proof": evidence},
    }
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, review(current, content_rating=selection))
    saved = await read(factory, issue_id)
    assert saved.source_labels["content_rating"] == source_label

    async def refresh(value):
        gcd = IssueAdapter(
            profile.model_copy(
                update={
                    "source": source,
                    "identity_namespace": Namespace.GCD,
                    "external_id": "9000",
                    "series_external_id": "2999",
                    "content_rating": value,
                }
            )
        )
        async with factory() as session:
            result = await refresh_issue_from_sources(
                session,
                issue_id,
                gcd_api_enabled=api_enabled,
                registry=reader(gcd, gcd_api_enabled=api_enabled),
            )
            assert result.rating_review == (value == "Ages 15+")
            await session.commit()
        return await read(factory, issue_id)

    assert (await refresh(label)).age_classification == "Mature"
    different = await refresh("Ages 15+")
    assert different.values["content_rating"] == label
    assert different.age_classification == "Mature"
    assert different.source_labels["content_rating"] == source_label
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(different, content_rating={"source": "clear", "protect": True}),
        )
    blank = await refresh("Teen")
    assert not blank.values["content_rating"] and "content_rating" in blank.protected_fields


@pytest.mark.parametrize(
    "second_status",
    [SourceStatus.OK, SourceStatus.DISABLED, SourceStatus.FEATURE_DISABLED, SourceStatus.TIMEOUT],
)
async def test_issue_refresh_uses_verified_secondary_provider_for_missing_fields(
    identity_probe_db, second_status
):
    _, factory, _ = identity_probe_db
    issue_id, profile = await seed_gcd_link(factory)
    metron = IssueAdapter(profile.model_copy(update={"title": "Metron title"}))
    second_source = (
        Source.GCD_API_V2 if second_status is SourceStatus.FEATURE_DISABLED else Source.GCD_LOCAL
    )
    gcd = IssueAdapter(
        profile.model_copy(
            update={
                "source": second_source,
                "identity_namespace": Namespace.GCD,
                "external_id": "9000",
                "series_external_id": "2999",
                "page_count": 64,
                "title": "Lower priority title",
                "content_rating": "Ages 15+",
            }
        ),
        status=SourceStatus.TIMEOUT if second_status is SourceStatus.TIMEOUT else SourceStatus.OK,
    )
    registry = reader(metron, gcd)
    if second_status is SourceStatus.DISABLED:
        registry.runtime[second_source] = runtime(second_source, enabled=False, revision=1)
    async with factory() as session:
        result = await refresh_issue_from_sources(
            session, issue_id, gcd_api_enabled=False, registry=registry
        )
        assert [(item.source, item.status) for item in result.outcomes] == (
            [(second_source, SourceStatus.TIMEOUT)] if second_status is SourceStatus.TIMEOUT else []
        )
        await session.commit()
        issue = await session.get(Issue, issue_id)
        assert issue.title == "Metron title"
        assert issue.page_count == (64 if second_status is SourceStatus.OK else None)
        assert issue.content_rating == ("Ages 15+" if second_status is SourceStatus.OK else None)
        assert issue.age_classification is None
        panel = await read_issue_links(session, issue_id, gcd_api_enabled=False)
        origins = {item.field: item for item in panel.origins}
        assert origins["title"].source is Source.METRON_API
        if second_status is SourceStatus.OK:
            assert origins["page_count"].source is Source.GCD_LOCAL
            assert origins["content_rating"].source is Source.GCD_LOCAL
    assert metron.calls == [("issue", "100")]
    assert gcd.calls == (
        []
        if second_status in {SourceStatus.DISABLED, SourceStatus.FEATURE_DISABLED}
        else [("issue", "9000")]
    )
