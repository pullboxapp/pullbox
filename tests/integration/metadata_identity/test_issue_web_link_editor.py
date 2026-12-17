"""Reviewed reference links are not a way to reassign the comic's provider identity."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_issue_links import ProviderIssueLink
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from pullbox.services.issue_reference_pages import remember_metron_pages
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import (
    edit,
    no_control,
    no_progress,
)
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)
from tests.unit.test_metadata_source_reads import issue_row

A = "https://publisher.example/edition"
B = "https://author.example/interview"
C = "https://publisher.example/bonus%20art"
MI_ID = "https://metron.cloud/issue/42/"


async def test_verified_pages_follow_exact_issues_and_primary_preference(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    metron = "https://metron.cloud/issue/absolute-superman-2025-21/"
    locg = "https://leagueofcomicgeeks.com/comic/9713919/absolute-superman-21"
    gcd = "https://www.comics.org/issue/2852996/"
    cv = "https://comicvine.gamespot.com/issue/4000-1181743/"
    async with prepared(factory, tmp_path) as (path, _, plan):
        state = plan.target.binding.metadata
        issue = state.issues[0].local_id
        async with factory.begin() as session:
            (await session.get(Series, state.series.local_id)).comicvine_id = 311
            (await session.get(Issue, issue)).comicvine_id = 1181743
            for ns, identifier, address in (
                ("comicvine", "1181743", None),
                ("gcd", "2852996", None),
                ("locg", "9713919", locg),
            ):
                claim = dict(
                    identity_namespace=ns,
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
                session.add(
                    SeriesExternalIdentity(
                        series_id=state.series.local_id, external_id="311", **claim
                    )
                )
                session.add(
                    IssueExternalIdentity(
                        issue_id=issue, external_id=identifier, resource_url=address, **claim
                    )
                )
            await remember_metron_pages(
                session,
                [
                    (
                        issue,
                        issue_row(external_id="42", series_external_id="12", resource_url=metron),
                    )
                ],
            )
        library = await read(factory, issue)
        assert {r.url for r in library.provider_links} == {metron, locg, gcd, cv}
        assert sum(r.primary for r in library.provider_links) == 1
        async with factory.begin() as session:
            saved = await save_issue_library(
                session,
                issue,
                review(
                    library, web_links=dict(source="library", protect=False, primary_provider="gcd")
                ),
            )
        assert [r.url for r in saved.provider_links if r.primary] == [gcd]
        await edit(factory, issue, {"title": {"source": "custom", "value": "The title"}})
        ci, mi = documents(path)
        assert set(ci.findtext("Web").split()) == {metron, locg, gcd, cv}
        assert {n.text for n in mi.findall("URLs/URL")} == {metron, locg, gcd, cv}
        assert [n.text for n in mi.findall("URLs/URL[@primary='true']")] == [gcd]
        assert await saved_links(factory, issue) == []
        # A provider-only primary change works even without any custom URLs.
        current = await read(factory, issue)
        draft = ManagedIssueReview(
            library_revision=current.revision,
            edits={"web_links": dict(source="library", protect=False, primary_provider="metron")},
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue, editor=draft)).preview
        assert preview.ready
        await write_file_metadata(
            factory,
            issue,
            preview.review_key,
            uuid4(),
            limit=1000000,
            editor=draft,
            check_control=no_control,
            progress=no_progress,
        )
        ci, mi = documents(path)
        assert [n.text for n in mi.findall("URLs/URL[@primary='true']")] == [metron]
        assert len(mi.findall("URLs/URL")) == len(ci.findtext("Web").split()) == 4
        assert (await read(factory, issue)).primary_provider == "metron"


async def test_stale_page_cannot_become_primary(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (_, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as session:
            session.add(
                IssueExternalIdentity(
                    issue_id=issue,
                    identity_namespace="gcd",
                    external_id="2852996",
                    verification_state="stale",
                    evidence_kind="provider_result",
                )
            )
        stale = await read(factory, issue)
        assert not stale.primary_provider and not stale.provider_links
        with pytest.raises(ValueError, match="primary"):
            async with factory.begin() as session:
                await save_issue_library(
                    session,
                    issue,
                    review(
                        stale,
                        web_links=dict(source="library", protect=False, primary_provider="gcd"),
                    ),
                )


@pytest.mark.parametrize(
    "address",
    [
        "https://leagueofcomicgeeks.com/comic/32/other-1",
        "https://leagueofcomicgeeks.com/comic/31/",
        "https://leagueofcomicgeeks.com/comic/31/test-1?token=secret",
        "https://leagueofcomicgeeks.com.example/comic/31/test-1",
        "https://leagueofcomicgeeks.com/comic/31/../42",
    ],
)
def test_never_offer_unverified_locg_address(address):
    assert ProviderIssueLink.page(IdentityNamespace.LOCG, "31", address) is None


async def test_verified_issue_pages_are_automatic_and_separate_from_custom_links(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    metron = "https://metron.cloud/issue/example-1992-50-x/"
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as session:
            await session.execute(
                text("UPDATE issue_external_identities SET resource_url=:url WHERE issue_id=:id"),
                dict(url=metron, id=issue),
            )
        library = await read(factory, issue)
        assert [(r.url, r.primary) for r in library.provider_links] == [(metron, True)]
        assert "web_links" not in library.structured
        await edit(factory, issue, {"web_links": {"source": "custom", "value": [{"url": B}]}})
        ci, mi = documents(path)
        assert sorted(ci.findtext("Web").split()) == sorted([metron, B])
        assert [(n.text, n.get("primary")) for n in mi.findall("URLs/URL")] == [
            (B, None),
            (metron, "true"),
        ]
        assert mi.findtext("IDS/ID") == "42"
        await edit(
            factory,
            issue,
            {"web_links": {"source": "custom", "value": [{"url": B, "primary": True}]}},
        )
        ci, mi = documents(path)
        assert sorted(ci.findtext("Web").split()) == sorted([metron, B])
        assert [n.text for n in mi.findall("URLs/URL[@primary='true']")] == [B]
        assert await saved_links(factory, issue) == [(0, B, True)]
        assert not (await read(factory, issue)).provider_links[0].primary


async def saved_links(factory, issue):
    async with factory() as session:
        return (
            await session.execute(
                text(
                    "SELECT position,url,is_primary FROM issue_links "
                    "WHERE issue_id=:issue ORDER BY position"
                ),
                {"issue": issue},
            )
        ).all()


async def test_reference_primary_is_optional_and_moves_with_its_url(identity_probe_db):
    _, factory, _ = identity_probe_db
    series, issue, data = await seed(factory)

    async def save(urls, primary=None, protect=False):
        initial = await read(factory, issue)
        rows = [dict(url=url, primary=url == primary) for url in urls]
        edit = dict(source="custom", value=rows, protect=protect)
        async with factory.begin() as session:
            await save_issue_library(session, issue, review(initial, web_links=edit))
        assert await saved_links(factory, issue) == [
            (i, url, url == primary) for i, url in enumerate(urls)
        ]

    await save([A, B])
    await save([A, B], A)
    await save([A, B], B)
    await save([B, A], B, protect=True)
    async with factory() as session:
        assert await refresh_series_from_sources(
            session, series, registry=refresh_registry(RefreshAdapter(data))
        )
        await session.commit()
    saved = await read(factory, issue)
    assert saved.structured["web_links"] == [
        {"url": B, "primary": True},
        {"url": A, "primary": False},
    ]
    assert "web_links" in saved.protected_fields
    with pytest.raises(IntegrityError):
        async with factory.begin() as session:
            await session.execute(
                text("UPDATE issue_links SET is_primary=true WHERE issue_id=:id"), {"id": issue}
            )
    async with factory.begin() as session:
        await save_issue_library(
            session, issue, review(saved, web_links=dict(source="clear", protect=True))
        )
    assert await saved_links(factory, issue) == []
    cleared = await read(factory, issue)
    assert "web_links" not in cleared.structured and "web_links" in cleared.protected_fields


async def test_primary_only_drift_cannot_be_silently_replaced(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    current = await read(factory, issue)
    async with factory.begin() as session:
        saved = await save_issue_library(
            session,
            issue,
            review(
                current,
                web_links=dict(source="custom", value=[dict(url=C, primary=True)], protect=False),
            ),
        )
        await session.execute(
            text("UPDATE issue_links SET is_primary=false WHERE issue_id=:id"), {"id": issue}
        )
    with pytest.raises(ValueError, match="Reference links changed"):
        async with factory.begin() as session:
            await save_issue_library(
                session, issue, review(saved, web_links=dict(source="clear", protect=False))
            )
    assert await saved_links(factory, issue) == [(0, C, False)]


async def test_edit_cannot_turn_separate_urls_into_legacy_import_evidence(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        web = f"https://comicvine.gamespot.com/archive/\nhttps://other.example/4000-989/ {A}"
        await source(factory, plan, path, "", "", ci_extra=f"<Web>{web}</Web>")
        before = path.read_bytes()
        changes = {"web_links": {"source": "custom", "value": [{"url": B}]}}
        assert (await preview(factory, issue, changes)).ready
        assert path.read_bytes() == before
        await edit(factory, issue, changes)
        assert documents(path)[0].findtext("Web") == web.replace(A, B)


async def test_edit_clear_and_recheck_web_links_preserves_provider_evidence(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        # A provider link belongs only to the document containing it.
        ci_id = "https://www.comics.org/issue/234/"
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Web>{ci_id} {A}</Web>",
            mi_extra=(
                f'<URLs><URL primary="false">{MI_ID}</URL>'
                f'<URL primary="1">{A}</URL><URL>{B}</URL></URLs>'
            ),
        )
        before = path.read_bytes()
        initial = await preview(factory, issue)
        fields = {r.key: r for r in initial.editor_fields}
        assert initial.ready and "issue.web_links" in fields
        row = fields["issue.web_links"]
        assert row.editable and row.input_type == "links"
        assert [(r.url, r.primary) for r in row.link_draft] == [(A, True), (B, False)]
        assert ci_id not in str(row.options) and MI_ID not in str(row.options)
        assert await saved_links(factory, issue) == []
        choices = {
            "web_links": {"source": "custom", "value": [{"url": C, "primary": True}, {"url": B}]}
        }
        assert (await preview(factory, issue, choices)).ready and path.read_bytes() == before
        await edit(factory, issue, choices)
        assert await saved_links(factory, issue) == [(0, C, True), (1, B, False)]
        ci, mi = documents(path)
        assert ci.findtext("Web").split() == [ci_id, C, B]
        assert [(n.text, n.get("primary")) for n in mi.findall("URLs/URL")] == [
            (MI_ID, "false"),
            (C, "true"),
            (B, None),
        ]
        assert (
            mi.findtext("IDS/ID") == "42"
            and ci.findtext("Number") == mi.findtext("Number") == "50-X"
        )
        saved = next(
            r for r in (await preview(factory, issue)).editor_fields if r.key == "issue.web_links"
        )
        assert saved.overridden and not saved.differs
        await edit(factory, issue, {"web_links": {"source": "clear"}})
        assert await saved_links(factory, issue) == []
        ci, mi = documents(path)
        assert ci.findtext("Web") == ci_id and [
            (n.text, n.get("primary")) for n in mi.findall("URLs/URL")
        ] == [(MI_ID, "false")]
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"page bytes"
        await source(factory, plan, path, "", "", ci_extra=f"<Web>{A}</Web>")
        drift = await preview(factory, issue)
        assert not drift.ready and any(c.key == "xml.Web" for c in drift.conflicts)


async def test_primary_identity_stays_primary_and_invalid_choices_do_not_write(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Web>{B}</Web>",
            mi_extra=f'<URLs><URL primary="1">{MI_ID}</URL><URL>{A}</URL></URLs>',
        )
        before = path.read_bytes()
        row = next(
            r for r in (await preview(factory, issue)).editor_fields if r.key == "issue.web_links"
        )
        assert row.primary_link_locked and row.editable
        with pytest.raises(IssueMetadataEditError, match="primary"):
            await preview(
                factory,
                issue,
                {"web_links": {"source": "custom", "value": [{"url": B, "primary": True}]}},
            )
        for bad in (
            MI_ID,
            "https://elsewhere.example/4000-99/",
            "https://u:p@example.com/link",
            "not a URL",
        ):
            with pytest.raises(ValidationError):
                await preview(
                    factory, issue, {"web_links": {"source": "custom", "value": [{"url": bad}]}}
                )
        assert path.read_bytes() == before
        await edit(factory, issue, {"web_links": {"source": "ComicInfo.xml"}})
        assert await saved_links(factory, issue) == [(0, B, False)]
        assert (await read(factory, issue)).source_labels["web_links"] == "ComicInfo.xml"
        assert [(n.text, n.get("primary")) for n in documents(path)[1].findall("URLs/URL")] == [
            (MI_ID, "1"),
            (B, None),
        ]


async def test_existing_private_link_does_not_leak_into_review_or_block_other_fields(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        private = A + "?access_token=private-fixture"
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Web>{private}</Web>",
            mi_extra=f"<URLs><URL>{A}</URL></URLs>",
        )
        result = await preview(factory, issue)
        row = next(r for r in result.editor_fields if r.key == "issue.web_links")
        assert result.ready and not row.editable and "private-fixture" not in row.model_dump_json()
        with pytest.raises(IssueMetadataEditError):
            await preview(factory, issue, {"web_links": {"source": "clear"}})
        await edit(factory, issue, {"review": {"source": "custom", "value": "Worth reading"}})
        assert documents(path)[0].findtext("Web") == private


async def test_clear_cannot_remove_an_unverified_comicvine_issue_url(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        provider_url = "https://comicvine.gamespot.com/book/4000-7/"
        await source(factory, plan, path, "", "", ci_extra=f"<Web>{provider_url} {B}</Web>")
        before = path.read_bytes()
        with pytest.raises(ArchiveMetadataRenderError, match="unverified_identity"):
            await preview(factory, issue, {"web_links": {"source": "clear"}})
        assert path.read_bytes() == before


async def test_external_private_link_can_release_a_saved_override_without_rewriting(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra=f"<Web>{B}</Web>")
        await edit(factory, issue, {"web_links": {"source": "ComicInfo.xml"}})
        await source(
            factory, plan, path, "", "", ci_extra=f"<Web>{A}?access_token=private-fixture</Web>"
        )
        sig = path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns
        result = await preview(factory, issue)
        row = next(r for r in result.editor_fields if r.key == "issue.web_links")
        assert not result.ready and row.editable and row.reset_only
        with pytest.raises(IssueMetadataEditError):
            await preview(factory, issue, {"web_links": {"source": "library"}})
        await edit(factory, issue, {"web_links": {"source": "reset"}})
        assert sig == (path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns)
