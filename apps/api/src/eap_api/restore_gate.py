"""The read-mostly API of a quiesced restore: every call that can change something (webhooks, the MCP and A2A doors and
AG-UI included, which are all POSTs) answers 503 until the operator releases the platform. Reads answer, and a person
can still sign in to look."""

from __future__ import annotations

import anyio
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from eap_api.service_deps.restore_quiesce import restore_gate_of
from eap_api.services.restore_quiesce import RestoreGate

CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SIGN_IN_PATHS = frozenset({
    "/api/v1/local-auth/sign-in", "/api/v1/local-auth/refresh", "/api/v1/local-auth/sign-out",
})
RETRY_AFTER_SECONDS = 60
MESSAGE = (
    "The platform was restored from a backup and is read-only until an operator releases it. Nothing was changed."
)


class RestoreGateMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._gate: RestoreGate | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") not in CHANGING or scope.get("path") in SIGN_IN_PATHS:
            await self.app(scope, receive, send)
            return
        if self._gate is None:
            self._gate = restore_gate_of(scope["app"])
        if not await anyio.to_thread.run_sync(self._gate.quiesced):
            await self.app(scope, receive, send)
            return
        response = JSONResponse(
            {"detail": MESSAGE, "code": "restore_quiesced"}, status_code=503,
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )
        await response(scope, receive, send)
