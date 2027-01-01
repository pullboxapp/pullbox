"""Shared interactive key issuance. Never expose credential material in the audit."""

from fastapi import Request

from pullbox.api.deps import DbSession, InteractiveOperatorUser
from pullbox.models.audit_log import AuditEventType
from pullbox.schemas.auth import (
    APIKeyCreate,
    APIKeyCreatedResponse,
    APIKeyResponse,
    ScopedKeyCreate,
)
from pullbox.services.audit_service import AuditService, source_ip_from_request
from pullbox.services.auth_service import AuthService


async def issue_key(
    request: Request,
    body: APIKeyCreate | ScopedKeyCreate,
    user: InteractiveOperatorUser,
    session: DbSession,
) -> APIKeyCreatedResponse:
    scopes = body.scopes if isinstance(body, ScopedKeyCreate) else None
    raw, key = await AuthService.generate_api_key(
        session, user.id, body.name, body.expires_at, scopes=scopes
    )
    # Use one transaction: SQLite already holds a writer for the new credential.
    await AuditService.log_event(
        session,
        AuditEventType.API_KEY_CREATED,
        source_ip=source_ip_from_request(request),
        user_id=user.id,
        username=user.username,
        detail=f"API key '{body.name}' created",
        metadata={"key_id": key.id, "scopes": key.scopes},
    )
    return APIKeyCreatedResponse(key=raw, api_key=APIKeyResponse.model_validate(key))
