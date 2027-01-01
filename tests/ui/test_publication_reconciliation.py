"""Publication changes require a current operator preview and explicit selection."""

import re
import sys
from pathlib import Path

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import SeriesType
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.integration.metadata_identity.test_publication_reconciliation import seed

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/reconcile-metadata"


async def test_saved_publication_preview_reopens_and_checks_selection(
    authenticated_client, sec_db, monkeypatch
):
    from pullbox.utilities import router
    from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor
    from pullbox.utilities.job_queue import JobQueueManager

    manager = JobQueueManager(sec_db)
    manager.register_executor("metadata_enrichment", EnrichmentExecutor)
    monkeypatch.setattr(router, "_queue_manager", manager)
    monkeypatch.setattr(router, "_schedule_dispatch", lambda queue: None)
    async with sec_db.begin() as db:
        series, _, _ = await seed(db)
        sid = series.id
    client = authenticated_client
    cookie = client.cookies[SESSION_COOKIE_NAME]
    headers = {
        "HX-Request": "true",
        "Origin": "http://testserver",
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(cookie),
    }
    endpoint = URL + "/publications/preview"
    assert (await client.post(endpoint, data={"publication_q": "Collection"})).status_code == 403
    response = await client.post(endpoint, headers=headers, data={"publication_q": "Collection"})
    assert response.status_code == 200
    path = response.headers["HX-Redirect"]
    run = path.split("publication_run=")[1].split("#")[0]
    assert "Queued" in (await client.get(path)).text
    await manager.dispatch_next()
    assert run in (await client.get(URL)).text
    review = await client.get(path)
    assert "no-store" in review.headers["cache-control"]
    assert "A Collection" in review.text
    token = re.search(r'name="preview_token" value="([^"]+)"', review.text).group(1)
    data = {
        "publication_run": run,
        "publication_page": "1",
        "preview_token": token,
        "selected": f"series:{sid}:publication_type",
    }
    stale = await client.post(
        URL + "/publications", headers=headers, data={**data, "publication_order": "desc"}
    )
    assert "Nothing was changed" in stale.text
    applied = await client.post(URL + "/publications", headers=headers, data=data)
    assert "Updated 1 publication field." in applied.text
    assert "Already applied" in (await client.get(path)).text
    replay = await client.post(URL + "/publications", headers=headers, data=data)
    assert "Nothing was changed" in replay.text
    missing = await client.get(URL + "?publication_run=" + "a" * 32)
    assert missing.status_code == 404


async def test_publications_are_opt_in_searchable_and_never_post(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        series = Series(title="Trade <One>", sort_title="Trade One", series_type=SeriesType.TPB)
        db.add_all([series, Series(title="Another", sort_title="Another")])
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, issue_type=IssueType.TPB)
        db.add(issue)
        await db.flush()
        sid, iid = series.id, issue.id
    page = await authenticated_client.get(URL)
    assert 'id="publication-preview"' in page.text
    assert "Preview publication details" in page.text
    assert "Trade &lt;One&gt;" not in page.text
    response = await authenticated_client.get(
        URL, params={"publication_page": 1, "publication_q": "Trade"}
    )
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"].split(", ")
    panel = response.text.split('id="publication-preview"', 1)[1].split("</section>", 1)[0]
    assert "Trade &lt;One&gt;" in panel and "Another" not in panel
    assert f'href="/series/{sid}"' in panel and f'href="/issues/{iid}"' in panel
    assert "Not enough evidence" in panel
    assert 'method="post"' not in panel and "Apply" not in panel and 'type="checkbox"' not in panel


async def test_publications_page_preserves_filter_and_reports_bound_sources(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        for i in range(21):
            row = Series(title=f"Group & {i:02d} Omnibus", sort_title=f"{i:02d}", year_start=2024)
            db.add(row)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=row.id,
                    external_id=str(1000 + i),
                    identity_namespace=IdentityNamespace.METRON,
                    verification_state=IdentityVerificationState.VERIFIED,
                    evidence_kind=IdentityEvidenceKind.USER_SELECTION,
                )
            )
    params = {"publication_page": 1, "publication_q": "Group &"}
    first = await authenticated_client.get(URL, params=params)
    assert "Group &amp; 19 Omnibus" in first.text and "Group &amp; 20 Omnibus" not in first.text
    assert "publication_page=2" in first.text and "Group%20%26" in first.text
    params["publication_page"] = 2
    last = await authenticated_client.get(URL, params=params)
    assert "Group &amp; 20 Omnibus" in last.text and "Group &amp; 19 Omnibus" not in last.text
    assert "Not enough evidence" in last.text
    assert "Metron is disabled" in last.text
    assert "No current series data" not in last.text


async def test_publication_selection_requires_csrf_and_current_preview(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        series, _, _ = await seed(db)
        sid = series.id
    args = {"publication_page": "1", "publication_q": "Collection"}
    action = URL + "/publications"
    result = await authenticated_client.get(URL, params=args)
    form = re.search(rf'<form method="post" action="{action}".*?</form>', result.text, re.S)
    assert form and "Apply selected fields" in form.group()
    assert len(re.findall('name="selected"', form.group())) == 2
    assert 'type="checkbox"' in form.group() and 'name="selected" checked' not in form.group()
    proof = re.search(r'name="preview_token" value="([^"]+)"', form.group()).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = dict(args, preview_token=proof, selected=f"series:{sid}:publication_type")
    assert (await authenticated_client.post(action, data=data, headers=headers)).status_code == 403
    cookie = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(cookie)
    invalid = dict(data, selected=f"series:{sid}:binding")
    assert (
        "Nothing was changed"
        in (await authenticated_client.post(action, data=invalid, headers=headers)).text
    )
    response = await authenticated_client.post(action, data=data, headers=headers)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert (
        "Updated 1 publication field." in response.text
        and "No files were changed." in response.text
    )
    assert 'value="Collection"' in response.text and "Verified fields: 1" in response.text
    assert f'value="series:{sid}:publication_type"' not in response.text
    assert f'value="series:{sid}:edition_types"' in response.text
    assert (
        "Nothing was changed"
        in (await authenticated_client.post(action, data=data, headers=headers)).text
    )
