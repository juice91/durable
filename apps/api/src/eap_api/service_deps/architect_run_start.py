"""Provider of the check behind a connected chat product's workflow start or schedule change
(eap_api.services.architect_run_start)."""

from __future__ import annotations

from typing import Any

from eap_iam import Principal

from eap_api.deps import database_engine_of, iam_of, mcp_oauth_store_of
from eap_api.mcp_oauth_settings import McpOAuthSettings
from eap_api.service_deps.iam import authz_of
from eap_api.services.access import Access
from eap_api.services.architect_run_start import ArchitectRunStartService
from eap_run_store.link_outbox import LinkOutboxStore


def build_architect_run_start_service(app: Any) -> ArchitectRunStartService:
    def access_for(person: Principal) -> Access:
        return Access(authz_of(app), person, LinkOutboxStore(database_engine_of(app)))

    return ArchitectRunStartService(
        mcp_oauth_store_of(app), iam_of(app).membership, access_for, McpOAuthSettings.from_env())
