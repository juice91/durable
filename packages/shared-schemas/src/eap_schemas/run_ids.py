"""Run ids: the ids callers choose, and the ids the platform derives.

A caller-chosen run id (REST, MCP control) is a random UUID (version 4). Every id the platform derives from other ids
(child runs, scheduled runs, subscription and follow-up turns, protocol adapters) is a version 5 UUID, so the two sets
never meet. Whoever finds a run under a derived id adopts it only when it is the run it would have created
(`eap_run_store.require_derived_run`), and fails with `DERIVED_RUN_MISMATCH` otherwise.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from pydantic import AfterValidator

CLIENT_RUN_ID_MESSAGE = "run_id must be a random (version 4) UUID"
DERIVED_RUN_MISMATCH = "derived_run_mismatch"


def require_client_run_id(value: uuid.UUID) -> uuid.UUID:
    if value.version != 4:  # None unless the variant is RFC 4122
        raise ValueError(CLIENT_RUN_ID_MESSAGE)
    return value


# The type of a `run_id` field in a public request body.
ClientRunId = Annotated[uuid.UUID, AfterValidator(require_client_run_id)]

__all__ = ["CLIENT_RUN_ID_MESSAGE", "DERIVED_RUN_MISMATCH", "ClientRunId", "require_client_run_id"]
