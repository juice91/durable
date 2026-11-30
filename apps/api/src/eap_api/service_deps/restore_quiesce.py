"""Provider of the restore gate (middleware and startup: they have the app, no request)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Depends, Request

from eap_api.deps import restore_quiesce_store_of
from eap_api.services.restore_quiesce import RestoreGate


def restore_gate_of(app: Any) -> RestoreGate:
    return RestoreGate(restore_quiesce_store_of(app))


def get_restore_gate(request: Request) -> RestoreGate:
    return restore_gate_of(request.app)


RestoreGateDep = Annotated[RestoreGate, Depends(get_restore_gate)]
