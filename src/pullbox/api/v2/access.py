"""V2 integrations use scoped keys, not ambient browser credentials."""

from typing import Annotated

from fastapi import Security
from fastapi.security import APIKeyHeader

from pullbox.api.deps import DbSession
from pullbox.core.api_keys import ApiScope
from pullbox.services.auth_service import ApiPrincipal, AuthService

_header = APIKeyHeader(name="X-API-Key", scheme_name="PullboxV2", auto_error=False)


class Require:
    """The same list drives authorization and the OpenAPI permission declaration."""

    def __init__(self, *scopes: ApiScope):
        self.scopes = scopes

    @property
    def schema(self) -> dict[str, list[str]]:
        return {"x-required-scopes": [scope.value for scope in self.scopes]}

    async def __call__(
        self, session: DbSession, key: Annotated[str | None, Security(_header)]
    ) -> ApiPrincipal:
        return await AuthService.authorize_scoped_key(session, key, self.scopes)
