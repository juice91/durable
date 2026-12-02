"""Provider of the model probe service (the API's background loop: it has the app, no request)."""

from __future__ import annotations

from typing import Any

from eap_api.deps import database_engine_of
from eap_api.services.model_probes import ModelProbeService
from eap_run_store import ModelProbeStore


def build_model_probe_service(app: Any, max_age_days: int) -> ModelProbeService:
    return ModelProbeService(ModelProbeStore(database_engine_of(app)), max_age_days=max_age_days)
