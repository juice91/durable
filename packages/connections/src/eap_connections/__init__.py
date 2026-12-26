"""Service connections: service definitions, auth modes and where a credential may be sent. Pure: no network."""

from eap_connections.definitions import CUSTOM, FieldSpec, ProbeRequest, ServiceDefinition, definitions
from eap_connections.modes import (
    MODES,
    STEP_MODES,
    ApiTokenAuth,
    Attached,
    Auth,
    BasicAuth,
    ConnectionConfigError,
    NoAuth,
    attach,
    check_conflict,
    credential_keys,
)
from eap_connections.target import Target, host_allowed, request_url, resolve_target

__all__ = [
    "CUSTOM",
    "MODES",
    "STEP_MODES",
    "ApiTokenAuth",
    "Attached",
    "Auth",
    "BasicAuth",
    "ConnectionConfigError",
    "FieldSpec",
    "NoAuth",
    "ProbeRequest",
    "ServiceDefinition",
    "Target",
    "attach",
    "check_conflict",
    "credential_keys",
    "definitions",
    "host_allowed",
    "request_url",
    "resolve_target",
]
