"""Reviewed issue links and single-issue refresh never rematch or modify files."""

import os
import sys
from datetime import date

import pytest
from sqlalchemy import func, select

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from tests.api.test_metadata_sources_api import csrf, policy
from tests.api.test_series_metadata_links import confirmation
from tests.unit.test_metadata_source_reads import issue_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def issue_target(authenticated_client, sec_db, monkeypatch):
    configured = await authenticated_client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(authenticated_client),
    )
    assert configured.status_code == 200
    async with sec_db.begin() as session:
        series = Series(title="Existing series", sort_title="existing", path="/kept/original")
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="metron",
                external_id="42",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issue = Issue(
            series_id=series.id,
            issue_number=50,
            issue_number_text="50-X",
            title="My manual title",
            status=IssueStatus.OWNED,
            manual_skip=True,
        )
        session.add(issue)
        await session.flush()
        issue_id = issue.id

    async def detail(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                external_id=external_id,
                title="Provider title",
                description="Provider description",
                cover_date=date(1999, 1, 1),
                page_count=32,
            ),
        )

    async def candidates(self, source, external_id, *, page=1):
        assert external_id == "42"
        return MetadataFetch(
            status=SourceStatus.OK, data=MetadataPage(results=[issue_row()], total=1)
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", candidates)
    return issue_id


def url(issue_id):
    return f"/api/v1/issues/{issue_id}/metadata-links"


async def preview(client, issue_id):
    return await client.post(
        url(issue_id) + "/preview",
        json={"source": "metron_api", "external_id": "123"},
        headers=csrf(client),
    )


async def link(client, issue_id):
    result = await preview(client, issue_id)
    assert result.status_code == 200, result.text
    result = await client.post(
        url(issue_id) + "/confirm", json=confirmation(result.json()), headers=csrf(client)
    )
    assert result.status_code == 200, result.text


@pytest.mark.parametrize(
    ("status", "delay", "message"),
    [
        (SourceStatus.TIMEOUT, 1, "request timed out; try again in 1 second"),
        (
            SourceStatus.AUTHENTICATION_FAILED,
            None,
            "credentials were rejected; check Metadata settings",
        ),
        (SourceStatus.NOT_FOUND, None, "could not find this issue. Choose another match"),
    ],
)
async def test_failed_issue_review_has_specific_action_and_preserves_parent(
    authenticated_client, issue_target, sec_db, monkeypatch, status, delay, message
):
    async def unavailable(self, source, external_id):
        return MetadataFetch(status=status, retry_after_seconds=delay)

    monkeypatch.setattr(MetadataSourceRegistry, "issue", unavailable)
    result = await preview(authenticated_client, issue_target)
    assert result.status_code == 409 and message in result.json()["detail"]
    assert "Metron" in result.json()["detail"]
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(IssueIdentityEvent)) == 0
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 0
        assert (
            await session.scalar(select(SeriesExternalIdentity))
        ).verification_state == "verified"


async def test_issue_review_candidates_confirmation_and_panel(
    authenticated_client, issue_target, sec_db
):
    panel = await authenticated_client.get(url(issue_target))
    assert panel.status_code == 200, panel.text
    assert panel.json()["sources"][0]["series_external_id"] == "42"
    candidates = await authenticated_client.post(
        url(issue_target) + "/candidates",
        json={"source": "metron_api", "page": 1},
        headers=csrf(authenticated_client),
    )
    assert candidates.status_code == 200
    assert candidates.json()["data"]["results"][0]["issue_number_text"] == "50-x"
    assert (
        candidates.json()["data"]["results"][0]["page_url"]
        == "/api/v1/metadata/metron/issue/123/page"
    )
    result = await preview(authenticated_client, issue_target)
    assert result.status_code == 200
    data = result.json()
    assert data["current"]["issue_number_text"] == "50-X"
    assert data["current"].get("page_count", "missing") is None
    assert data["review"]["verification_state"] == "observed"
    for replayed in (False, True):
        confirmed = await authenticated_client.post(
            url(issue_target) + "/confirm",
            json=confirmation(data),
            headers=csrf(authenticated_client),
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["replayed"] is replayed
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.title == "My manual title" and issue.issue_number_text == "50-X"
        assert issue.status is IssueStatus.OWNED and issue.manual_skip
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "123"
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1
    page = await authenticated_client.get(f"/issues/{issue_target}")
    assert 'data-testid="issue-metadata-links"' in page.text
    assert "Refresh metadata" in page.text


@pytest.mark.parametrize(
    "problem", [None, "wrong_parent", "stale_parent", "rejected_issue", "changed"]
)
async def test_metron_issue_link_uses_explicit_parent_and_issue_ids(
    authenticated_client, issue_target, sec_db, monkeypatch, problem
):
    from pullbox.core.metadata_identity import ExternalIdentityRef as Ref
    from pullbox.core.metadata_identity import IdentityNamespace as Namespace
    from pullbox.core.metadata_identity import MetadataEntityKind as Kind
    from tests.unit.test_metadata_discovery import row

    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_target)
        session.add(
            SeriesExternalIdentity(
                series_id=issue.series_id,
                identity_namespace="comicvine",
                external_id="500",
                verification_state="stale" if problem == "stale_parent" else "verified",
                evidence_kind="user_selection",
            )
        )
        (await session.get(Series, issue.series_id)).comicvine_id = 500

    async def profile(self, source, external_id):
        assert external_id == "42"
        data = row(source, external_id)
        data.cross_identities = [
            Ref(Namespace.COMICVINE, Kind.SERIES, "999" if problem == "wrong_parent" else "500"),
            Ref(Namespace.GCD, Kind.SERIES, "600"),
        ]
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def detail(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                cross_identities=[
                    Ref(Namespace.COMICVINE, Kind.ISSUE, "501"),
                    Ref(Namespace.GCD, Kind.ISSUE, "601"),
                ]
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    result = await preview(authenticated_client, issue_target)
    if problem in {"wrong_parent", "stale_parent"}:
        assert result.status_code == 409
        async with sec_db() as session:
            assert await session.scalar(select(IssueExternalIdentity)) is None
        return
    assert result.status_code == 200, result.text
    data = result.json()
    if problem in {"rejected_issue", "changed"}:
        async with sec_db.begin() as session:
            if problem == "changed":
                (await session.get(Issue, issue_target)).title = "Changed after preview"
            else:
                from pullbox.core.metadata_identity_events import prepare_identity_event
                from tests.integration.metadata_identity.test_attachment_service import _request

                saved = prepare_identity_event(_request(issue_target, "501", kind=Kind.ISSUE))
                session.add(
                    IssueIdentityEvent(
                        issue_id=issue_target,
                        identity_namespace=Namespace.COMICVINE,
                        external_id="501",
                        verification_state="rejected",
                        evidence_kind="user_selection",
                        event_key=saved.event_key,
                        request_fingerprint=saved.request_fingerprint,
                        request_json=saved.request_json,
                    )
                )
        result = await authenticated_client.post(
            url(issue_target) + "/confirm",
            json=confirmation(data),
            headers=csrf(authenticated_client),
        )
        assert result.status_code == 409, result.text
        async with sec_db() as session:
            assert await session.scalar(select(IssueExternalIdentity)) is None
            assert set(await session.scalars(select(SeriesExternalIdentity.external_id))) == {
                "42",
                "500",
            }
        return
    for replay in (False, True):
        result = await authenticated_client.post(
            url(issue_target) + "/confirm",
            json=confirmation(data),
            headers=csrf(authenticated_client),
        )
        assert result.status_code == 200, result.text
        assert result.json()["replayed"] is replay
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.comicvine_id == 501 and issue.title == "My manual title"
        assert issue.status is IssueStatus.OWNED and issue.manual_skip
        assert set(await session.scalars(select(SeriesExternalIdentity.external_id))) == {
            "42",
            "500",
            "600",
        }
        links = list(await session.scalars(select(IssueExternalIdentity)))
        assert {r.external_id for r in links} == {"123", "501", "601"}
        assert all(r.revision == 1 and r.verification_state == "verified" for r in links)
    assert {ref["external_id"] for ref in data["additional_links"]} == {"501", "600", "601"}


@pytest.mark.parametrize("change", ["parent", "number", "crosswalk", "identity"])
async def test_wrong_provider_issue_is_not_recorded(
    authenticated_client, issue_target, sec_db, monkeypatch, change
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )

    async def wrong(self, source, external_id):
        updates = {
            "parent": {"series_external_id": "99"},
            "number": {"issue_number_text": "50-o"},
            "identity": {"external_id": "999"},
            "crosswalk": {
                "cross_identities": [
                    ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "2")
                ]
            },
        }
        return MetadataFetch(status=SourceStatus.OK, data=issue_row(**updates[change]))

    if change == "crosswalk":
        async with sec_db.begin() as session:
            (await session.get(Issue, issue_target)).comicvine_id = 1
    monkeypatch.setattr(MetadataSourceRegistry, "issue", wrong)
    result = await preview(authenticated_client, issue_target)
    assert result.status_code == 409, result.text
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(IssueIdentityEvent)) == 0


@pytest.mark.parametrize("change", ["parent", "target", "policy", "owner"])
async def test_issue_review_rechecks_authority_before_confirmation(
    authenticated_client, issue_target, sec_db, change
):
    result = await preview(authenticated_client, issue_target)
    assert result.status_code == 200
    if change == "policy":
        await authenticated_client.put(
            "/api/v1/metadata/sources/metron_api",
            json=policy(revision=1, enabled=False),
            headers=csrf(authenticated_client),
        )
    else:
        async with sec_db.begin() as session:
            issue = await session.get(Issue, issue_target)
            if change == "parent":
                claim = await session.scalar(select(SeriesExternalIdentity))
                claim.external_id = "99"
                claim.revision += 1
            elif change == "target":
                issue.title = "New manual edit"
            else:
                other = Issue(series_id=issue.series_id, issue_number=51, issue_number_text="51")
                session.add(other)
                await session.flush()
                session.add(
                    IssueExternalIdentity(
                        issue_id=other.id,
                        identity_namespace="metron",
                        external_id="123",
                        verification_state="verified",
                        evidence_kind="user_selection",
                    )
                )
    result = await authenticated_client.post(
        url(issue_target) + "/confirm",
        json=confirmation(result.json()),
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409, result.text
    async with sec_db() as session:
        assert (
            await session.scalar(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == issue_target)
            )
            is None
        )


async def test_library_number_review_only_accepts_the_saved_choices(
    authenticated_client, issue_target, sec_db
):
    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_target)
        issue.alternative_number = "100"
        issue.legacy_number = "0100-B"
        issue.alternate_number = "03"
    client = authenticated_client
    endpoint = f"/api/v1/issues/{issue_target}/metadata-editor/library"
    headers = csrf(client)
    response = (await client.get(endpoint)).json()
    assert response["number_conflict"]["legacy"] == "0100-B"
    assert "legacy_number" not in response["values"]
    body = {"library_revision": response["revision"], "number_choice": "legacy"}
    forged = {**body, "edits": {"title": {"source": "clear", "protect": True}}}
    assert (await client.patch(endpoint, json=forged, headers=headers)).status_code == 422
    saved = await client.patch(endpoint, json=body, headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["number_conflict"] is None
    assert (await client.patch(endpoint, json=body, headers=headers)).status_code == 409
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.legacy_number is None and issue.alternative_number == "0100-B"
        assert issue.alternate_number == "03" and issue.issue_number_text == "50-X"
        assert issue.title == "My manual title"


async def test_library_editor_without_a_file_explicit_locks_stale_edits_and_refresh(
    authenticated_client, issue_target, sec_db
):
    client = authenticated_client
    base = f"/api/v1/issues/{issue_target}"
    endpoint = base + "/metadata-editor/library"
    headers = csrf(client)
    initial = await client.get(endpoint)
    assert initial.status_code == 200, initial.text
    assert initial.json()["values"]["title"] == "My manual title"
    body = {
        "library_revision": initial.json()["revision"],
        "edits": {
            "title": {"source": "custom", "value": "My edit", "protect": False},
            "description": {"source": "clear", "protect": True},
            "page_count": {"source": "custom", "value": "45", "protect": True},
        },
    }
    assert (await client.patch(endpoint, json=body)).status_code == 403
    saved = await client.patch(endpoint, json=body, headers=headers)
    assert saved.status_code == 200, saved.text
    assert (await client.patch(endpoint, json=body, headers=headers)).status_code == 409
    current = (await client.get(endpoint)).json()
    assert set(current["protected_fields"]) == {"description", "page_count"}
    assert current["source_labels"]["title"] == "Custom"
    assert current["source_labels"]["description"] == "None"
    await link(client, issue_target)
    refreshed = await client.post(base + "/refresh-metadata", headers=headers)
    assert refreshed.status_code == 200, refreshed.text
    result = (await client.get(endpoint)).json()
    assert result["values"]["title"] == "Provider title"
    assert result["values"]["description"] == ""
    assert result["values"]["page_count"] == "45"
    assert result["source_labels"]["title"] == "Metron"
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.issue_number_text == "50-X" and issue.manual_skip
        assert issue.status is IssueStatus.OWNED


async def test_issue_reopen_does_not_refill_a_protected_empty_summary(
    authenticated_client, issue_target, sec_db, monkeypatch
):
    from types import SimpleNamespace

    from pullbox.providers.metadata.comicvine import ComicVineProvider

    calls = []

    async def lookup(self, external_id, **kwargs):
        calls.append(external_id)
        return SimpleNamespace(
            description="Refilled", comicvine_url=None, store_date=None, cover_url=None
        )

    monkeypatch.setattr(ComicVineProvider, "get_issue", lookup)
    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_target)
        issue.comicvine_id = 456
    endpoint = f"/api/v1/issues/{issue_target}/metadata-editor/library"
    original = (await authenticated_client.get(endpoint)).json()
    response = await authenticated_client.patch(
        endpoint,
        json={
            "library_revision": original["revision"],
            "edits": {"description": {"source": "clear", "protect": True}},
        },
        headers=csrf(authenticated_client),
    )
    assert response.status_code == 200, response.text
    assert (await authenticated_client.get(f"/issues/{issue_target}")).status_code == 200
    assert not calls
    assert (await authenticated_client.get(endpoint)).json()["values"]["description"] == ""


async def test_editor_credits_remember_a_verified_choice_across_lock_and_refresh(
    authenticated_client, issue_target, monkeypatch
):
    from pullbox.schemas.metadata_credits import MetadataCredit

    client = authenticated_client
    await link(client, issue_target)
    base = f"/api/v1/issues/{issue_target}"
    editor = base + "/metadata-editor"
    calls = []

    async def credits(self, source, external_id):
        calls.append(external_id)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(credits=(MetadataCredit(name="Daniel Way", role="writer"),)),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", credits)
    row = (await client.post(editor + "/sources", json={}, headers=csrf(client))).json()["sources"][
        0
    ]
    choice = {"source": row["source"], "proof": row["proofs"]["credits"]}
    value = row["values"]["credits"]

    async def save(edit):
        revision = (await client.get(editor + "/library")).json()["revision"]
        return await client.patch(
            editor + "/library",
            json={
                "library_revision": revision,
                "edits": {"credits": edit},
            },
            headers=csrf(client),
        )

    manual = {"source": "custom", "value": value, "protect": True}
    assert (await save(manual)).json()["source_labels"]["credits"] == "Custom"
    selected = {**manual, "selection": choice}
    assert (await save({**selected, "value": "Someone Else | artist"})).status_code == 409
    assert (
        await save({**selected, "selection": {**choice, "source": "gcd_local"}})
    ).status_code == 409
    saved = await save(selected)
    assert saved.status_code == 200, saved.text
    assert saved.json()["source_labels"]["credits"] == "Metron"
    assert "credits" in saved.json()["protected_fields"]
    assert calls == ["123"]
    assert (await client.post(base + "/refresh-metadata", headers=csrf(client))).status_code == 200
    linked = (await client.get(url(issue_target))).json()
    origin = next(o for o in linked["origins"] if o["field"] == "credits")
    assert origin["copied_from"] == "metron_api" and origin["user_override"]
    unlocked = await save({"source": "reset", "protect": False})
    assert unlocked.json()["source_labels"]["credits"] == "Metron"
    typed = await save({**manual, "value": "New Creator | writer"})
    assert typed.json()["source_labels"]["credits"] == "Custom"


async def test_verified_metron_content_rating_selection_preserves_source_and_classification(
    authenticated_client, issue_target, monkeypatch
):
    from pullbox.providers.metadata.metron_normalization import issue as metron_issue

    client = authenticated_client
    await link(client, issue_target)
    editor = f"/api/v1/issues/{issue_target}/metadata-editor"
    calls = []

    async def detail(self, source, external_id):
        calls.append(external_id)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=metron_issue(
                {
                    "id": 123,
                    "series": {"id": 42},
                    "number": "50-X",
                    "rating": {"id": 4, "name": "Mature"},
                    "isbn": "0-306-40615-2",
                    "variants": [{"id": 456}],
                    "upc": "036000291452",
                    "price": "3.99",
                    "price_currency": "USD",
                    "average_rating": "4.5",
                }
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    original = (await client.get(editor + "/library")).json()
    assert (await client.get(editor + "/sources")).json()["can_fetch"]
    assert calls == []
    fetched = await client.post(editor + "/sources", json={}, headers=csrf(client))
    row = fetched.json()["sources"][0]
    assert row["values"]["content_rating"] == "Mature"
    assert not (row["values"].keys() & {"isbn", "upc", "gtin", "prices"})
    edit = {
        "source": "custom",
        "value": "Mature",
        "protect": False,
        "selection": {"source": row["source"], "proof": row["proofs"]["content_rating"]},
    }
    saved = await client.patch(
        editor + "/library",
        json={"library_revision": original["revision"], "edits": {"content_rating": edit}},
        headers=csrf(client),
    )
    assert saved.status_code == 200, saved.text
    reopened = (await client.get(editor + "/library")).json()
    assert reopened["source_labels"]["content_rating"] == "Metron"
    assert reopened["values"]["content_rating"] == reopened["age_classification"] == "Mature"
    assert calls == ["123"]


@pytest.mark.parametrize("target", ["issue", "parent"])
async def test_issue_comparison_survives_cache_loss_but_not_link_revision(
    authenticated_client, issue_target, sec_db, monkeypatch, target
):
    from datetime import UTC, datetime

    from pullbox.models.metadata_identity import IssueProviderObservation
    from pullbox.schemas.metadata_sources import EditionChoices
    from pullbox.services.metadata_read_cache import MetadataReadCache

    client = authenticated_client
    await link(client, issue_target)
    editor = f"/api/v1/issues/{issue_target}/metadata-editor"
    url = editor + "/sources"
    calls = []

    async def detail(self, source, external_id):
        calls.append(external_id)
        if len(calls) > 1:
            return MetadataFetch(status=SourceStatus.RATE_LIMITED, retry_after_seconds=60)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                title="Fetched title",
                featured_names=(("character", "Logan"),),
                list_choices={"characters": ("Logan",)},
                resource_ids={"characters": ("32",)},
                edition_choices=EditionChoices(label="Main listing", prices="2.99 USD"),
                image_url="https://example.invalid/cover?private=do-not-store",
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    before = (await client.get(editor + "/library")).json()
    first = (await client.post(url, json={}, headers=csrf(client))).json()["sources"][0]
    assert first["values"]["title"] == "Fetched title"
    # The mock is above the transport cache, so no cache entry can supply the values.
    opened = (await client.get(url)).json()["sources"][0]
    assert opened["values"] == first["values"]
    assert opened["resource_ids"] == {"characters": ["32"]}
    assert opened["featured_choices"] == first["featured_choices"]
    assert opened["field_labels"]["prices"] == "Metron (Main listing)"
    assert calls == ["123"]
    failed = (await client.post(url, json={}, headers=csrf(client))).json()["sources"][0]
    assert failed["status"] == "rate_limited" and failed["notice"]
    assert failed["values"] == first["values"] and failed["checked_at"] == first["checked_at"]
    assert failed["proofs"] == first["proofs"]
    after = (await client.get(editor + "/library")).json()
    # Discovery adds an option, not a saved cast member or an accepted field.
    options = after.pop("character_options")
    original = before.pop("character_options")
    assert after == before
    assert options.pop("revision") != original.pop("revision")
    assert original.pop("profiles") == []
    (logan,) = options.pop("profiles")
    assert (logan["name"], logan["label"]) == ("Logan", "Metron #32")
    assert options == original
    async with sec_db.begin() as db:
        saved = (await db.scalars(select(IssueProviderObservation))).one()
        assert not {"image_url", "resource_url", "proofs"} & saved.values_json.keys()
        identity = IssueExternalIdentity if target == "issue" else SeriesExternalIdentity
        owner = (await db.scalars(select(identity))).one()
        owner.revision += 1

    async def warm(self, source, revision, external_id):
        return datetime.now(UTC), issue_row(title="Unbound cache entry")

    monkeypatch.setattr(MetadataReadCache, "peek_issue", warm)
    assert not (await client.get(url)).json()["sources"][0]["values"]
    assert calls == ["123", "123"]


async def test_issue_fetch_reuses_only_identical_linked_details(
    authenticated_client, issue_target, monkeypatch
):
    from datetime import UTC, datetime

    from pullbox.services.metadata_read_cache import MetadataReadCache

    client = authenticated_client
    await link(client, issue_target)
    url = f"/api/v1/issues/{issue_target}/metadata-editor/sources"
    checked = datetime.now(UTC)
    page_url = "https://metron.cloud/issue/example-1992-50-x/"
    warm = issue_row(title="Cached issue", resource_url=page_url)
    calls = []

    async def cached(self, source, revision, external_id):
        return checked, warm

    async def live(self, source, external_id):
        calls.append(external_id)
        return MetadataFetch(status=SourceStatus.OK, data=issue_row(title="Live issue"))

    monkeypatch.setattr(MetadataReadCache, "peek_issue", cached)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", live)
    for _ in range(2):
        result = await client.post(url, json={}, headers=csrf(client))
        row = result.json()["sources"][0]
        assert row["values"]["title"] == "Cached issue"
        assert datetime.fromisoformat(row["checked_at"]) == checked
    assert not calls
    library = url.removesuffix("/sources") + "/library"
    links = (await client.get(library)).json()["provider_links"]
    assert [page["url"] for page in links] == [page_url]
    panel = await client.get(f"/api/v1/issues/{issue_target}/metadata-links")
    assert panel.status_code == 200
    assert [
        (row["namespace"], row["external_id"], row["page_url"])
        for row in panel.json()["identities"]
    ] == [(page["namespace"], page["external_id"], page["url"]) for page in links]
    assert not calls
    warm = issue_row(
        title="Different parent",
        series_external_id="888",
        resource_url="https://metron.cloud/issue/other/",
    )
    result = await client.post(url, json={}, headers=csrf(client))
    assert result.json()["sources"][0]["values"]["title"] == "Live issue"
    assert calls == ["123"]
    assert (await client.get(library)).json()["provider_links"] == links


async def test_issue_comparison_requires_exact_parent_and_number_and_explicit_api_fetch(
    authenticated_client, issue_target, monkeypatch
):
    client = authenticated_client
    await link(client, issue_target)
    endpoint = f"/api/v1/issues/{issue_target}/metadata-editor/sources"
    calls = []
    changes = {}

    async def detail(self, source, external_id):
        calls.append(external_id)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(title="Provider value", **changes),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    local = await client.get(endpoint)
    assert local.status_code == 200, local.text
    assert not calls and local.json()["can_fetch"]
    fetched = await client.post(endpoint, json={}, headers=csrf(client))
    assert calls == ["123"]
    assert fetched.json()["sources"][0]["values"]["title"] == "Provider value"
    for wrong in (
        {"series_external_id": "888"},
        {"issue_number_text": "50"},
        {"external_id": "999"},
    ):
        changes.clear()
        changes.update(wrong)
        rejected = await client.post(endpoint, json={}, headers=csrf(client))
        assert rejected.json()["sources"][0]["values"] == {}
    assert (await client.get(endpoint.removesuffix("sources") + "library")).json()["values"][
        "title"
    ] == "My manual title"


async def test_issue_refresh_links_only_crosswalks_with_explicit_series_proof(
    authenticated_client, issue_target, sec_db, monkeypatch
):
    from pullbox.core.metadata_identity import ExternalIdentityRef as Ref
    from pullbox.core.metadata_identity import IdentityNamespace as Namespace
    from pullbox.core.metadata_identity import MetadataEntityKind as Kind
    from tests.unit.test_metadata_discovery import row

    await link(authenticated_client, issue_target)

    async def profile(self, source, external_id):
        data = row(source, external_id)
        data.cross_identities = [Ref(Namespace.GCD, Kind.SERIES, "600")]
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def detail(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                description="Fresh details",
                cross_identities=[
                    Ref(Namespace.GCD, Kind.ISSUE, "601"),
                    Ref(Namespace.COMICVINE, Kind.ISSUE, "501"),
                ],
            ),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", detail)
    result = await authenticated_client.post(
        f"/api/v1/issues/{issue_target}/refresh-metadata", headers=csrf(authenticated_client)
    )
    assert result.status_code == 200, result.text
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.comicvine_id is None and issue.description == "Fresh details"
        assert set(await session.scalars(select(SeriesExternalIdentity.external_id))) == {
            "42",
            "600",
        }
        assert set(await session.scalars(select(IssueExternalIdentity.external_id))) == {
            "123",
            "601",
        }


async def test_issue_refresh_fills_gaps_and_preserves_manual_fields_and_ownership(
    authenticated_client, issue_target, sec_db, monkeypatch
):
    await link(authenticated_client, issue_target)
    result = await authenticated_client.post(
        f"/api/v1/issues/{issue_target}/refresh-metadata", headers=csrf(authenticated_client)
    )
    assert result.status_code == 200, result.text
    panel = await authenticated_client.get(url(issue_target))
    origins = {item["field"]: item for item in panel.json()["origins"]}
    assert origins["description"]["source"] == "metron_api"
    assert origins["title"]["source"] is None
    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.title == "My manual title" and issue.description == "Provider description"
        assert issue.page_count == 32 and issue.release_date == date(1999, 1, 1)
        assert issue.issue_number_text == "50-X" and issue.status is IssueStatus.OWNED
        assert issue.manual_skip
        issue.description = "Later manual edit"

    panel = await authenticated_client.get(url(issue_target))
    origins = {item["field"]: item for item in panel.json()["origins"]}
    assert origins["description"]["user_override"], "Show current local edits, not stale provenance"

    async def updated(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(title="New title", description="Updated description", page_count=40),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", updated)
    result = await authenticated_client.post(
        f"/api/v1/issues/{issue_target}/refresh-metadata", headers=csrf(authenticated_client)
    )
    assert result.status_code == 200, result.text
    panel = await authenticated_client.get(url(issue_target))
    origins = {item["field"]: item for item in panel.json()["origins"]}
    assert origins["description"]["user_override"]
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.description == "Later manual edit" and issue.page_count == 40


async def test_issue_refresh_endpoint_fills_proven_cached_store_date(
    authenticated_client, issue_target, sec_db
):
    from pullbox.services.whats_new_cache_service import WhatsNewCacheService

    await link(authenticated_client, issue_target)
    async with sec_db.begin() as session:
        issue = await session.get(Issue, issue_target)
        session.add(
            SeriesExternalIdentity(
                series_id=issue.series_id,
                identity_namespace="locg",
                external_id="77",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await WhatsNewCacheService().upsert_upcoming(
            session,
            payload={
                "weeks": [
                    {
                        "issues": [
                            {
                                "locg_issue_id": 1001,
                                "locg_series_id": 77,
                                "metron_issue_id": 123,
                                "issue_number": "50-x",
                                "store_date": "2026-09-30",
                                "series": {"locg_series_id": 77, "metron_series_id": 42},
                            }
                        ]
                    }
                ]
            },
        )
    response = await authenticated_client.post(
        f"/api/v1/issues/{issue_target}/refresh-metadata", headers=csrf(authenticated_client)
    )
    assert response.status_code == 200, response.text
    panel = await authenticated_client.get(url(issue_target))
    origin = next(item for item in panel.json()["origins"] if item["field"] == "store_date")
    assert origin["source"] is None
    assert origin["passive_release"]["match_kind"] == "exact_issue"
    assert origin["passive_release"]["issue_number_text"] == "50-X"
    async with sec_db() as session:
        issue = await session.get(Issue, issue_target)
        assert issue.store_date == date(2026, 9, 30) and issue.release_date == date(1999, 1, 1)
        assert issue.status is IssueStatus.OWNED and issue.manual_skip
        assert issue.title == "My manual title"
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 1


async def test_link_and_refresh_require_operator_csrf_and_parent_link(
    authenticated_client, unauthenticated_client, sec_api_key, issue_target, sec_db
):
    for endpoint in (
        url(issue_target) + "/preview",
        f"/api/v1/issues/{issue_target}/refresh-metadata",
    ):
        body = (
            {"source": "metron_api", "external_id": "123"} if endpoint.endswith("preview") else None
        )
        assert (await authenticated_client.post(endpoint, json=body)).status_code == 403
        assert (await unauthenticated_client.post(endpoint, json=body)).status_code in {401, 403}
        assert (
            await unauthenticated_client.post(
                endpoint, json=body, headers={"X-API-Key": sec_api_key}
            )
        ).status_code in {401, 403}
    async with sec_db.begin() as session:
        (await session.scalar(select(SeriesExternalIdentity))).verification_state = "stale"
    panel = await authenticated_client.get(url(issue_target))
    assert panel.status_code == 200 and panel.json()["sources"] == []
    assert (await preview(authenticated_client, issue_target)).status_code == 409


async def test_initial_sync_disables_issue_refresh_without_hiding_links(
    authenticated_client, issue_target, sec_db
):
    from pullbox.models.series import IssueCatalogState

    await link(authenticated_client, issue_target)
    async with sec_db.begin() as session:
        (await session.scalar(select(Series))).issue_catalog_state = IssueCatalogState.HYDRATING
    panel = await authenticated_client.get(url(issue_target))
    assert panel.status_code == 200
    assert not panel.json()["can_refresh"]
    assert panel.json()["syncing"]
    assert panel.json()["identities"][0]["state"] == "verified"
