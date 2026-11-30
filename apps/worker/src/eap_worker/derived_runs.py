"""Adopting a child run found under its derived id (eap_schemas.run_ids)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from eap_run_store import DerivedRunMismatch
from eap_schemas.run_ids import DERIVED_RUN_MISMATCH

log = logging.getLogger("eap_worker.derived_runs")

# What a model is told when a tool call's child run id is taken.
DERIVED_RUN_MESSAGE = "The run id of this call is already used by a different run."


def adopting(work: Callable[[], dict[str, Any]], run_id: str, tenant_id: str, refused: dict[str, Any]) -> dict[str, Any]:
    """`work()`, or `refused` (the step's checkpointed refusal) when it found a run that is not the one it would have
    created: nothing of that run is read further, started or waited for."""
    try:
        return work()
    except DerivedRunMismatch as exc:
        log.warning(
            "%s: run=%s tenant=%s child=%s differs=%s",
            DERIVED_RUN_MISMATCH, run_id, tenant_id, exc.run_id, ",".join(exc.fields),
        )
        return refused
