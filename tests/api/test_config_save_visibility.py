"""Settings must be durable when the browser receives a success response."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox import database
from pullbox.api.deps import require_interactive_auth
from pullbox.api.v1.config import router
from pullbox.models.config import SystemConfig
from pullbox.models.user import User
from tests.sqlite_schema import create_test_schema


@pytest.mark.parametrize("commit_fails", [False, True])
async def test_refresh_policy_is_durable_at_response_start(tmp_path, monkeypatch, commit_fails):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
    key = "series_sidecars_on_refresh"
    factory = async_sessionmaker(engine, expire_on_commit=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_interactive_auth] = lambda: User(username="operator")
    monkeypatch.setattr(database, "get_session_factory", lambda: factory)
    observed = []

    async def observe(scope, receive, send):
        async def send_checked(message):
            if message["type"] == "http.response.start":
                async with factory() as reader:
                    row = await reader.get(SystemConfig, key)
                    observed.append((message["status"], row.value if row else None))
            await send(message)

        await app(scope, receive, send_checked)

    try:
        async with engine.begin() as conn:
            await create_test_schema(conn)
        if commit_fails:

            async def failed_commit(self):
                raise RuntimeError("simulated settings commit failure")

            monkeypatch.setattr(AsyncSession, "commit", failed_commit)
        transport = ASGITransport(app=observe, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.put("/config", json={"values": {key: "true"}})
        assert response.status_code == (500 if commit_fails else 200)
        assert observed == ([(500, None)] if commit_fails else [(200, "true")])
    finally:
        await engine.dispose()
