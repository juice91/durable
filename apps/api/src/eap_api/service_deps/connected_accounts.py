"""Providers of the connected-accounts services (see eap_api.service_deps.connections for the convention)."""

from __future__ import annotations

from typing import Annotated, Any

from eap_connected_accounts.oauth import HttpFactory
from eap_iam import MembershipSource, Principal
from eap_run_store import AuditStore
from eap_run_store.connected_accounts import ConnectedAccountStore
from eap_run_store.secrets import SecretStore
from eap_secrets import SecretsError, load_keyring
from fastapi import Depends
from sqlalchemy.engine import Engine

from eap_api.auth import Principal as ApiPrincipal
from eap_api.deps import (
    AuditStoreDep,
    EngineDep,
    IamDep,
    ProviderHttpDep,
    audit_store_of,
    database_engine_of,
    iam_of,
)
from eap_api.service_deps.iam import AccessDep, build_access
from eap_api.services.connected_accounts import (
    AccountMaintenance,
    Accounts,
    AppService,
    ConnectCallbackService,
    MyAccountsService,
)


def build_accounts(
    engine: Engine, audit: AuditStore, http: HttpFactory | None = None, clock: Any = None
) -> Accounts:
    """The store, broker and audit the services share. Without the platform key nothing sealed can be written or
    opened (the services answer 503); apps stay listable."""
    try:
        ring = load_keyring()
    except SecretsError:
        ring = None
    return Accounts(ConnectedAccountStore(engine, ring), audit, http=http, clock=clock)


def _secret_names(engine: Engine):
    def names(tenant_id: str) -> set[str]:
        return {row["name"] for row in SecretStore(engine, None).names(tenant_id)}

    return names


def get_app_service(
    engine: EngineDep, audit: AuditStoreDep, http: ProviderHttpDep, access: AccessDep, iam: IamDep
) -> AppService:
    return AppService(
        build_accounts(engine, audit, http), _secret_names(engine), access, account_prefixes=iam.account_subject_prefixes,
        connections_naming=SecretStore(engine, None).connections_naming,
    )


def get_my_accounts_service(
    engine: EngineDep, audit: AuditStoreDep, http: ProviderHttpDep, access: AccessDep
) -> MyAccountsService:
    return MyAccountsService(build_accounts(engine, audit, http), access)


def build_my_accounts_service(app: Any, principal: Principal) -> MyAccountsService:
    """For an entry point (or test) that holds an app and a core principal."""
    access = build_access(app, ApiPrincipal(tenant_id=principal.tenant_id, user_id=principal.subject, iam=principal))
    return MyAccountsService(build_accounts(database_engine_of(app), audit_store_of(app)), access)


def get_connect_callback_service(engine: EngineDep, audit: AuditStoreDep) -> ConnectCallbackService:
    return ConnectCallbackService(build_accounts(engine, audit).store)


_FROM_IAM: Any = object()


def build_account_maintenance(
    app: Any, *, http: HttpFactory | None = None, membership: MembershipSource | None = _FROM_IAM, clock: Any = None
) -> AccountMaintenance:
    accounts = build_accounts(database_engine_of(app), audit_store_of(app), http, clock)
    iam = iam_of(app)
    return AccountMaintenance(
        accounts, iam.membership if membership is _FROM_IAM else membership, iam.account_subject_prefixes
    )


AppServiceDep = Annotated[AppService, Depends(get_app_service)]
MyAccountsServiceDep = Annotated[MyAccountsService, Depends(get_my_accounts_service)]
ConnectCallbackServiceDep = Annotated[ConnectCallbackService, Depends(get_connect_callback_service)]
