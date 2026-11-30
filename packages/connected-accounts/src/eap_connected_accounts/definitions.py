"""The shipped provider definitions and the vetted app directory. A provider is code, reviewed like code: an admin
registers an OAuth client for one, and never types an endpoint, a scope or a host (design 1.1)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

IDENTITY_SCOPES = ("openid", "email")
READ = "read"
PRIVATE_WRITE = "private_write"
OUTWARD = "outward"


@dataclass(frozen=True)
class Capability:
    """What a person consents to, independently of the provider's scope strings. `released` False: defined, and no
    app or client may ask for it yet."""

    id: str
    title: str
    kind: str  # read | private_write | outward
    scopes: tuple[str, ...]
    released: bool = True


@dataclass(frozen=True)
class ProviderDefinition:
    """A provider's endpoints, the hosts the platform may call for them (`api_hosts`), the hosts that may receive its
    tokens (`resource_hosts`) and its capabilities."""

    id: str
    title: str
    authorize_url: str
    token_url: str
    revoke_url: str
    userinfo_url: str
    api_hosts: frozenset[str]
    resource_hosts: frozenset[str]
    capabilities: Mapping[str, Capability]
    authorize_params: Mapping[str, str] = field(default_factory=dict)
    incremental_param: tuple[str, str] | None = None
    identity_scopes: tuple[str, ...] = IDENTITY_SCOPES

    def scopes_for(self, capabilities: Iterable[str]) -> tuple[str, ...]:
        """The scopes to ask for: identity first, then each capability's, each once."""
        found = list(self.identity_scopes)
        for capability in capabilities:
            found += self.capabilities[capability].scopes
        return tuple(dict.fromkeys(found))

    def granted_capabilities(self, scopes: Iterable[str]) -> tuple[str, ...]:
        """The capabilities every scope of which is in `scopes` (what the provider actually granted)."""
        held = set(scopes)
        return tuple(c.id for c in self.capabilities.values() if set(c.scopes) <= held)


def _capabilities(*items: Capability) -> dict[str, Capability]:
    return {c.id: c for c in items}


def _google(name: str) -> tuple[str, ...]:
    return (f"https://www.googleapis.com/auth/{name}",)


GOOGLE = ProviderDefinition(
    id="google",
    title="Google",
    authorize_url="https://accounts.google.com/o/oauth2/v2/auth",
    token_url="https://oauth2.googleapis.com/token",
    revoke_url="https://oauth2.googleapis.com/revoke",
    userinfo_url="https://openidconnect.googleapis.com/v1/userinfo",
    api_hosts=frozenset({"oauth2.googleapis.com", "openidconnect.googleapis.com"}),
    resource_hosts=frozenset(
        {"gmailmcp.googleapis.com", "calendarmcp.googleapis.com", "drivemcp.googleapis.com"}
    ),
    capabilities=_capabilities(
        Capability("gmail.read", "Read mail", READ, _google("gmail.readonly")),
        # Google has no draft-only scope: this one also allows sending, so the platform separates the two per tool.
        Capability("gmail.draft", "Write drafts", PRIVATE_WRITE, _google("gmail.compose")),
        Capability("gmail.send", "Send mail", OUTWARD, _google("gmail.send"), released=False),
        Capability("calendar.read", "Read calendars", READ, _google("calendar.readonly")),
        Capability("calendar.write", "Change events", OUTWARD, _google("calendar.events"), released=False),
        Capability("drive.read", "Read files", READ, _google("drive.readonly")),
        Capability("drive.file", "Create and change files", PRIVATE_WRITE, _google("drive.file"), released=False),
    ),
    # A refresh token on every connect, and again on a reconnect.
    authorize_params={"access_type": "offline", "prompt": "consent"},
    incremental_param=("include_granted_scopes", "true"),
)

PROVIDERS: dict[str, ProviderDefinition] = {GOOGLE.id: GOOGLE}


def provider(provider_id: str) -> ProviderDefinition | None:
    return PROVIDERS.get(provider_id)


@dataclass(frozen=True)
class DirectoryApp:
    """One vetted app an admin may add."""

    id: str
    title: str
    summary: str
    provider: str
    capabilities: tuple[str, ...]


DIRECTORY: dict[str, DirectoryApp] = {
    app.id: app
    for app in (
        DirectoryApp("gmail", "Gmail", "Search and read mail, and write drafts.", "google", ("gmail.read", "gmail.draft")),
        DirectoryApp("google-calendar", "Google Calendar", "Read calendars and events.", "google", ("calendar.read",)),
        DirectoryApp("google-drive", "Google Drive", "Search and read files.", "google", ("drive.read",)),
    )
}
