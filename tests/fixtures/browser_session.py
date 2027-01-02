"""Request headers for browser route tests using a real, isolated session."""

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.models.user import User
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService


async def browser_headers(
    factory: async_sessionmaker[AsyncSession], username: str, password_hash: str
) -> dict[str, str]:
    async with factory.begin() as session:
        user = User(username=username, password_hash=password_hash)
        session.add(user)
        await session.flush()
        token = AuthService.create_session_token(user.id, user.session_version)
    csrf = AuthService.get_csrf_token_from_session(token)
    assert csrf is not None
    return {"Cookie": f"{SESSION_COOKIE_NAME}={token}", "X-CSRF-Token": csrf}
