"""The run store's connection kinds are the auth modes: it does not import `eap_connections`, so this keeps them one list."""

from eap_connections import MODES
from eap_run_store.kb_sources import CONNECTION_KINDS


def test_the_connection_kinds_are_the_auth_modes():
    assert set(CONNECTION_KINDS) == set(MODES)
