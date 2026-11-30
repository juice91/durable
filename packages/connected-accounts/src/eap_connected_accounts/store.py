"""What the broker needs from storage. `eap_run_store.connected_accounts.BrokerAccounts` implements it over Postgres.
Every method is blocking (the broker calls it off the event loop) and tenant-scoped."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class AccountSnapshot:
    """One account as the broker reads it, the credential opened."""

    tenant_id: str
    id: str
    provider: str
    status: str  # active | needs_reauth | revoking | revoked
    token_version: int
    refresh_token: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ClientCredentials:
    client_id: str
    client_secret: str = field(repr=False)


class AccountStore(Protocol):
    def snapshot(self, tenant_id: str, account_id: str) -> AccountSnapshot | None: ...

    def client(self, tenant_id: str, provider: str) -> ClientCredentials | None:
        """The tenant's OAuth client, its secret read now; None when none is registered or the secret is gone."""

    def claim_refresh(self, tenant_id: str, account_id: str, version: int, lease_until: datetime, now: datetime) -> bool:
        """Take the account's refresh lease when it is free and the account is active at `version`."""

    def release_refresh(self, tenant_id: str, account_id: str, lease_until: datetime) -> None:
        """Give the lease back, only if it is still the one taken."""

    def record_refresh(
        self, tenant_id: str, account_id: str, version: int, rotated: str | None, now: datetime, lease_until: datetime
    ) -> int | None:
        """After a refresh: store a rotated refresh token (which raises the version) and the last use, only while the
        account is active at `version` and the lease is still the one taken (nobody claimed it since). The version to
        cache under, or None when the account or the lease changed meanwhile: then nothing is written."""

    def mark_needs_reauth(
        self, tenant_id: str, account_id: str, version: int, reason: str, lease_until: datetime
    ) -> bool:
        """True when the account was active at `version`, under this lease, and now needs the person to connect
        again."""

    def mark_client_broken(self, tenant_id: str, provider: str, reason: str) -> None: ...

    def begin_revoke(self, tenant_id: str, account_id: str, now: datetime) -> bool:
        """Make the account unusable (`revoking`) and end its apps' connections; False when there is nothing to end."""

    def finish_revoke(self, tenant_id: str, account_id: str, now: datetime) -> None:
        """Delete the credential and mark the account `revoked`."""

    def pending_revocations(self) -> list[tuple[str, str, datetime]]:
        """(tenant, account, when asked) of every account still `revoking`, all tenants."""
