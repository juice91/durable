"""Provider of the run subscriptions service."""

from __future__ import annotations

import os
from typing import Annotated

from fastapi import Depends

from eap_api.deps import ApiKeyStoreDep, RunSubscriptionStoreDep, ScheduleStoreDep, SessionDep, StoresDep
from eap_api.service_deps.iam import AccessDep, AuthzServiceDep, IamDep
from eap_api.services.run_subscription_authorization import RunSubscriptionAuthorizationService
from eap_api.services.run_subscriptions import RunSubscriptionService


def get_run_subscription_service(
    session: SessionDep, store: RunSubscriptionStoreDep, stores: StoresDep, schedules: ScheduleStoreDep,
    access: AccessDep,
) -> RunSubscriptionService:
    return RunSubscriptionService(session, store, stores[0], schedules, access)


RunSubscriptionServiceDep = Annotated[RunSubscriptionService, Depends(get_run_subscription_service)]


def get_run_subscription_authorization_service(
    store: RunSubscriptionStoreDep, keys: ApiKeyStoreDep, iam: IamDep, authz: AuthzServiceDep
) -> RunSubscriptionAuthorizationService:
    return RunSubscriptionAuthorizationService(store, keys, iam.membership, authz, os.environ.get("EAP_SECRETS_KEY"))


RunSubscriptionAuthorizationServiceDep = Annotated[
    RunSubscriptionAuthorizationService, Depends(get_run_subscription_authorization_service)
]
