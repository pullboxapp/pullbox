"""Common API v2 request bounds, response shapes and error handling."""

from http import HTTPStatus
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from pullbox.schemas.pagination import PaginatedResponse

PREFIX = "/api/v2"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(Input):
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=2**31 - 1)

    def result[T](self, items: list[T], total: int) -> PaginatedResponse[T]:
        return PaginatedResponse(
            items=items,
            total=total,
            limit=self.limit,
            offset=self.offset,
            has_more=self.offset + len(items) < total,
        )


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": ErrorResponse, "description": HTTPStatus(code).phrase}
    for code in (401, 403, 404, 409, 422, 429, 500, 503)
}


def is_v2(request: Request) -> bool:
    path = request.url.path
    return path == PREFIX or path.startswith(PREFIX + "/")


def register_errors(app: FastAPI) -> None:
    # Keep v1 and HTML responses intact, including FastAPI's existing validation format.
    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> Response:
        if not is_v2(request):
            return await request_validation_exception_handler(request, exc)
        # Never echo input data, custom field names or validator contexts.
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Check the request fields and types.",
                }
            },
        )

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> Response:
        if not is_v2(request):
            return await http_exception_handler(request, exc)
        status = HTTPStatus(exc.status_code)
        return JSONResponse(
            status_code=status,
            headers=exc.headers,
            content={"error": {"code": status.name, "message": status.phrase}},
        )
