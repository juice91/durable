"""The run kinds the API's `kind` filters accept are the shared list every other reader uses."""

from __future__ import annotations

import os
from typing import Any

from eap_api.app import create_app
from eap_run_store import RUN_KINDS as STORE_RUN_KINDS
from eap_run_store import platform_reads
from eap_schemas import RUN_KINDS


# The eap_db pytest plugin points this at the session's migrated schema.
PG_URL = os.environ.get("EAP_TEST_DATABASE_URL", "postgresql+psycopg://eap_app:eap_app_password@localhost:54329/eap_app")


def _enum(schema: dict[str, Any]) -> list[str]:
    branches = schema.get("anyOf", [schema])
    return next(b["enum"] for b in branches if "enum" in b)


def test_every_run_kind_filter_accepts_exactly_the_shared_kinds():
    paths = create_app(database_url=PG_URL).openapi()["paths"]
    filters = {
        path: _enum(parameter["schema"])
        for path, item in paths.items()
        for parameter in item.get("get", {}).get("parameters", [])
        # The run-kind filters: other `kind` parameters (approvals, capabilities) never offer "kb_ingest".
        if parameter["name"] == "kind" and "kb_ingest" in str(parameter["schema"])
    }

    assert {"/api/v1/runs", "/api/v1/metrics/summary", "/api/v1/spans"} <= set(filters)
    assert {path: set(kinds) for path, kinds in filters.items()} == {path: set(RUN_KINDS) for path in filters}


def test_the_run_store_and_the_platform_reads_use_the_same_list():
    assert platform_reads.RUN_KINDS == STORE_RUN_KINDS == RUN_KINDS
