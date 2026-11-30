"""A run id a caller chooses is a random (version 4) UUID, at every public entry point."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from eap_api.bodies import WorkflowRunCreate
from eap_api.routes.knowledge import KnowledgeSearchRequest
from eap_api.routes.tools import ToolRunCreate
from eap_api.schemas import (
    DocumentPut,
    EvalRunCreate,
    IngestRunCreate,
    ReindexCreate,
    RunCreate,
    TurnCreate,
)
from eap_api.services.kb_sources import SyncCreate

BODIES: list[tuple[type, dict[str, Any]]] = [
    (RunCreate, {"input": "hi"}),
    (TurnCreate, {"input": "hi"}),
    (WorkflowRunCreate, {"input": {}}),
    (ToolRunCreate, {"input": {}}),
    (KnowledgeSearchRequest, {"query": "q"}),
    (DocumentPut, {"content": "x", "mime_type": "text/plain"}),
    (IngestRunCreate, {}),
    (ReindexCreate, {"embedding_model": "openai:m"}),
    (EvalRunCreate, {"suite_id": str(uuid.uuid4())}),
    (SyncCreate, {"mode": "full"}),
]
NOT_VERSION_4 = [
    str(uuid.uuid5(uuid.uuid4(), "name")),
    str(uuid.uuid3(uuid.uuid4(), "name")),
    str(uuid.NAMESPACE_DNS),  # a version 1 id, from the RFC
    "00000000-0000-0000-0000-000000000000",
    "12345678-1234-4234-1234-123456789012",  # the version digit without the RFC 4122 variant
]


@pytest.mark.parametrize("model, body", BODIES, ids=lambda value: getattr(value, "__name__", ""))
def test_a_request_body_takes_a_version_4_run_id_only(model, body):
    good = uuid.uuid4()
    assert model.model_validate({**body, "run_id": str(good).upper()}).run_id == good
    for value in NOT_VERSION_4:
        with pytest.raises(ValidationError) as caught:
            model.model_validate({**body, "run_id": value})
        assert [e["loc"] for e in caught.value.errors()] == [("run_id",)], value
