"""Publication details are an operator-only comparison, never an apply form."""

import sys
from pathlib import Path

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import SeriesType

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/reconcile-metadata"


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
