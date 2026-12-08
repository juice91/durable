"""The one translator from a service's refusal to the API's JSON error body.

The body is what the API has always answered: `{"detail": <message>, "code": <code>}`, plus `errors` (a list)
when the refusal has details. A stale revision (`Conflict` with `current`) answers 412 with `current_revision`
and `current`, and the `ETag` of the current revision, as eap_api.concurrency does.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from eap_api.concurrency import etag
from eap_api.services.errors import (
    Conflict,
    Forbidden,
    InvalidInput,
    NotFound,
    PayloadTooLarge,
    ServiceError,
    TooManyRequests,
    Unauthorized,
    Unavailable,
)

_STATUS: tuple[tuple[type[ServiceError], int], ...] = (
    (NotFound, 404),
    (Conflict, 409),
    (InvalidInput, 422),
    (Unauthorized, 401),
    (PayloadTooLarge, 413),
    (Forbidden, 403),
    (Unavailable, 503),
    (TooManyRequests, 429),
)


def status_of(exc: ServiceError) -> int:
    """The HTTP status of a refusal (a stale revision is 412, see service_error_response)."""
    if exc.http_status is not None:
        return exc.http_status
    return next((code for kind, code in _STATUS if isinstance(exc, kind)), 500)


def to_http_exception(exc: ServiceError) -> HTTPException:
    """The HTTPException a route used to raise for this refusal: same status, `detail` the structured
    `detail_object` when the refusal has one, else its message. For the wrappers that keep an old
    route-level function in place over a framework-free core."""
    return HTTPException(status_code=status_of(exc), detail=exc.message if exc.detail_object is None else exc.detail_object)


def service_error_response(exc: ServiceError) -> JSONResponse:
    status = status_of(exc)
    # What the policy engine refused (the caller's own request), added to either body shape.
    refused = {"refused": exc.refused} if isinstance(exc, Forbidden) and exc.refused is not None else {}
    if exc.detail_object is not None and not (isinstance(exc, Conflict) and exc.current is not None):
        return JSONResponse(status_code=status, content={"detail": exc.detail_object, **refused})
    body: dict[str, Any] = {"detail": exc.message, "code": exc.code, **refused}
    if exc.details is not None:
        body["errors"] = exc.details
    headers: dict[str, str] = {}
    if isinstance(exc, TooManyRequests):
        headers["Retry-After"] = str(exc.retry_after)
    if isinstance(exc, Conflict) and exc.current is not None:
        status = 412
        body["current_revision"] = exc.current_revision
        body["current"] = exc.current
        if exc.current_revision is not None:
            headers["ETag"] = etag(exc.current_revision)
    return JSONResponse(status_code=status, content=body, headers=headers or None)


def register(app: Any) -> None:
    @app.exception_handler(ServiceError)
    async def _service_error(_request: Request, exc: ServiceError) -> JSONResponse:
        return service_error_response(exc)
