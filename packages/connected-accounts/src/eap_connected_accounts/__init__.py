"""Connected accounts (docs/design/connected-accounts.md): each person connects their own account at a provider.

Provider definitions ship here as code (`definitions`); `oauth` is the authorization-code client with PKCE; `broker`
hands out access tokens at use time and disconnects accounts, over a storage protocol (`store`) the platform's run
store implements. No web framework, database, DBOS or agent code, and nothing here logs a token, a code, an account
address or a response body."""

from eap_connected_accounts.broker import AccountUnavailable, TokenBroker
from eap_connected_accounts.definitions import (
    DIRECTORY,
    IDENTITY_SCOPES,
    PROVIDERS,
    Capability,
    DirectoryApp,
    ProviderDefinition,
    provider,
)
from eap_connected_accounts.oauth import Identity, OAuthClient, OAuthError, TokenSet, digest, new_pkce, new_secret
from eap_connected_accounts.store import AccountSnapshot, AccountStore, ClientCredentials

__all__ = [
    "DIRECTORY",
    "IDENTITY_SCOPES",
    "PROVIDERS",
    "AccountSnapshot",
    "AccountStore",
    "AccountUnavailable",
    "Capability",
    "ClientCredentials",
    "DirectoryApp",
    "Identity",
    "OAuthClient",
    "OAuthError",
    "ProviderDefinition",
    "TokenBroker",
    "TokenSet",
    "digest",
    "new_pkce",
    "new_secret",
    "provider",
]
