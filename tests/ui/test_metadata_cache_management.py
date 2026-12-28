"""Only explicitly selected provider responses may be cleared by an operator."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from tests.api.test_metadata_sources_api import csrf

pytest_plugins = ["conftest_security"]
URL = "/utilities/metadata-cache"


async def test_cache_controls_preserve_quota_jobs_and_other_sources(authenticated_client, sec_db):
    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        for provider, kind, age in [
            ("metron_api", "source-read-v1", 1),
            ("comicvine_api", "source-read-v1", 1),
            ("comicvine", "get_issue", -1),
            ("locg", "locg-search-v1", 1),
            ("locg", "locg-budget-v1", -1),
            ("locg", "locg-artwork-budget-v1", -1),
            ("metron_api", "metron-quota-v1", -1),
            ("artwork", "library-artwork-v1", -1),
        ]:
            db.add(
                Entry(
                    provider_name=provider,
                    cache_kind=kind,
                    cache_key=kind,
                    payload={"do_not_show": "private provider data"},
                    request={},
                    fetched_at=now - timedelta(days=2),
                    expires_at=now + timedelta(days=age),
                )
            )
    client = authenticated_client
    page = await client.get(URL)
    assert page.status_code == 200
    assert "Manage metadata cache" in page.text and "private provider data" not in page.text
    assert "Clear obsolete" in page.text and "Unverified" in page.text
    assert (await client.post(URL, data={"target": "obsolete"})).status_code == 403
    response = await client.post(
        URL, data={"target": "obsolete"}, headers={**csrf(client), "HX-Request": "true"}
    )
    assert response.headers["HX-Redirect"] == f"{URL}?cleared=obsolete"
    async with sec_db() as db:
        assert len((await db.scalars(select(Entry.id))).all()) == 8
    assert (await client.post(URL, data={"target": "expired"})).status_code == 403
    for target in ("all", "artwork", "locg-budget-v1", "metron_api"):
        assert (
            await client.post(URL, data={"target": target}, headers=csrf(client))
        ).status_code == 422
    for target in ("expired", "metron", "locg"):
        response = await client.post(
            URL, data={"target": target}, headers=csrf(client), follow_redirects=False
        )
        assert response.status_code == 303
    async with sec_db() as db:
        left = set((await db.execute(select(Entry.provider_name, Entry.cache_kind))).tuples())
        assert ("comicvine_api", "source-read-v1") in left
        assert ("comicvine", "get_issue") not in left
        assert ("metron_api", "source-read-v1") not in left
        assert ("locg", "locg-search-v1") not in left
        assert {
            ("locg", "locg-budget-v1"),
            ("locg", "locg-artwork-budget-v1"),
            ("metron_api", "metron-quota-v1"),
            ("artwork", "library-artwork-v1"),
        } <= left
