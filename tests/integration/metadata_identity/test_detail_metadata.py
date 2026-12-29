"""Series chronology and verified issue details on both database backends."""

from datetime import date

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.ui.detail_metadata import load_detail_metadata
from pullbox.ui.series_detail_routes import load_series_issues_context
from tests.integration.metadata_identity.test_whats_new_issue_state import claim, prepare


async def test_store_date_sort_falls_back_to_cover_not_printed_publication(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        issue.store_date = date(2025, 12, 17)
        issue.release_date = date(2026, 2, 1)
        cover = Issue(series_id=series.id, issue_number=4, release_date=date(2026, 1, 1))
        partial = Issue(series_id=series.id, issue_number=5, publication_date="2024")
        s.add_all([cover, partial])
        await s.flush()
        for key, ordered in (("release_date", [issue, cover]), ("-release_date", [cover, issue])):
            page = await load_series_issues_context(s, series.id, None, 1, user_id=1, sort=key)
            assert page["issues"] == [*ordered, partial]


async def test_verified_link_replaces_unsafe_legacy_url_and_conflicts_do_not_reappear(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        issue.comicvine_id = 707
        issue.comicvine_url = "https://comicvine.gamespot.com/example/4000-707/"
        await claim(s, issue, IdentityNamespace.COMICVINE, 707, verified=False)
        assert (await load_detail_metadata(s, series, issue)).provider is None
        await claim(s, issue, IdentityNamespace.GCD, 733)
        provider = (await load_detail_metadata(s, series, issue)).provider
        assert provider and provider.label == "GCD"
        assert provider.url == "https://www.comics.org/issue/733/"
        assert not s.dirty


async def test_metron_without_slug_resolves_only_on_click_and_obeys_priority(
    identity_probe_db, tmp_path
):
    from pullbox.models.metadata_source import MetadataSourceConfig

    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        metron = MetadataSourceConfig(source="metron_api", enabled=True, priority=1)
        gcd = MetadataSourceConfig(source="gcd_api_v2", enabled=True, priority=5)
        s.add_all([metron, gcd])
        await claim(s, issue, IdentityNamespace.METRON, 188717)
        await claim(s, issue, IdentityNamespace.GCD, 123)
        provider = (await load_detail_metadata(s, series, issue)).provider
        assert provider and provider.url == "/api/v1/metadata/metron/issue/188717/page"
        metron.priority = 99
        await s.flush()
        provider = (await load_detail_metadata(s, series, issue)).provider
        assert provider and provider.label == "GCD"
        assert not s.dirty


async def test_legacy_provider_slug_cannot_change_identity_or_host(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        series.comicvine_id = 601
        series.comicvine_url = "https://comicvine.gamespot.com/another/4050-602/"
        issue.comicvine_id = 707
        issue.comicvine_url = "https://example.com/title/4000-707/"
        await s.flush()
        assert (
            await load_detail_metadata(s, series)
        ).provider.url == "https://comicvine.gamespot.com/volume/4050-601/"
        assert (
            await load_detail_metadata(s, series, issue)
        ).provider.url == "https://comicvine.gamespot.com/issue/4000-707/"


async def test_invalid_saved_metadata_does_not_prevent_opening_issue(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        broken = IssueMetadataBaseline(issue_id=issue.id, revision=1, snapshot_json="{}")
        s.add(broken)
        await s.flush()
        details = await load_detail_metadata(s, series, issue)
        assert not details.publication and not details.provider
        assert broken.snapshot_json == "{}" and not s.dirty


async def test_primary_reference_requires_exact_current_identity(identity_probe_db, tmp_path):
    from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues

    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        s.add(MetadataSourceConfig(source="comicvine_api", enabled=True, priority=0))
        await claim(s, issue, IdentityNamespace.COMICVINE, 777)
        await claim(s, issue, IdentityNamespace.GCD, 123)
        record = IssueMetadataBaseline(issue_id=issue.id, revision=1)
        s.add(record)
        for identifier, expected in [("123", "GCD"), ("456", "ComicVine")]:
            record.snapshot_json = MetadataSnapshot(
                entity_kind=MetadataEntityKind.ISSUE,
                identities=(
                    ExternalIdentityRef(
                        IdentityNamespace.GCD, MetadataEntityKind.ISSUE, identifier
                    ),
                ),
                values=MetadataValues(),
                primary_provider=IdentityNamespace.GCD,
            ).model_dump_json()
            await s.flush()
            provider = (await load_detail_metadata(s, series, issue)).provider
            assert provider and provider.label == expected
