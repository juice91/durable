"""The real API app in a uvicorn thread, for the run subscription tests: the worker asks it before each delivery."""

from __future__ import annotations

import dataclasses
import threading
from typing import Any

import pytest
import uvicorn

from eap_secrets import KEY_ENV, generate_key
from worker_tests.conftest import APP_DB_URL, wait_for


class SubscriptionApi:
    def __init__(self, app: Any, base: str, secrets_key: str) -> None:
        self.app, self.base, self.secrets_key = app, base, secrets_key

    def use(self, **parts: Any) -> None:
        """Replace the policy engine or the membership source the API asks."""
        from eap_api.deps import iam_of

        self.app.state.iam = dataclasses.replace(iam_of(self.app), **parts)


@pytest.fixture
def api(monkeypatch):
    """The API on a free port, and the worker (and any subprocess worker) pointed at it."""
    from eap_api.app import create_app

    monkeypatch.setenv("EAP_AUTH_MODE", "dev")  # the app starts with the local-only sign-in; no test calls it
    key = generate_key()
    monkeypatch.setenv(KEY_ENV, key)
    app = create_app(database_url=APP_DB_URL)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: server.started, timeout=30, interval=0.02, what="the API to start")
        base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        monkeypatch.setenv("EAP_API_INTERNAL_URL", base)
        yield SubscriptionApi(app, base, key)
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        app.state.database_engine.dispose()
