"""Providers of the agent message services."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import Depends

from eap_api.deps import AgentMessageStoreDep, ApiKeyStoreDep, StoresDep
from eap_api.service_deps.iam import AccessDep, AuthzServiceDep, IamDep
from eap_api.services.agent_messages import AgentMessageAuthorizationService, RunMessageService


def get_run_message_service(store: AgentMessageStoreDep, stores: StoresDep, access: AccessDep) -> RunMessageService:
    return RunMessageService(store, stores[0], access)


RunMessageServiceDep = Annotated[RunMessageService, Depends(get_run_message_service)]


def get_agent_message_authorization_service(
    store: AgentMessageStoreDep, keys: ApiKeyStoreDep, iam: IamDep, authz: AuthzServiceDep
) -> AgentMessageAuthorizationService:
    return AgentMessageAuthorizationService(store, keys, iam.membership, authz, os.environ.get("EAP_SECRETS_KEY"))


AgentMessageAuthorizationServiceDep = Annotated[
    AgentMessageAuthorizationService, Depends(get_agent_message_authorization_service)
]
