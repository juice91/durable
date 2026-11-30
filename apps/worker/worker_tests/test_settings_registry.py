"""The worker reads settings through the registry (eap_schemas.settings): the API and the worker give one variable one
meaning, and a bad value stops the worker at start. No database."""

from __future__ import annotations

import pytest

from eap_schemas import settings
from eap_schemas.settings import SettingError, SettingsError

from eap_worker import capabilities, kb_ingest, kb_source_sync, mcp_runtime_sweep, workflow, workflow_run
from eap_worker.app import validate_startup
from eap_worker.config import WorkerSettings


def _clear(monkeypatch) -> None:
    for name in settings.names():
        monkeypatch.delenv(name, raising=False)


def _start() -> None:
    validate_startup(WorkerSettings.from_env())


def test_the_defaults_start(monkeypatch) -> None:
    _clear(monkeypatch)
    _start()


@pytest.mark.parametrize("name", [
    s.name for s in settings.SETTINGS if "worker" in s.processes and s.kind != "str"
])
def test_every_typed_worker_setting_is_checked_at_start(monkeypatch, name) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv(name, "sk-fake-not-a-value")
    with pytest.raises(ValueError, match=name):
        _start()


@pytest.mark.parametrize("name,value", [
    # The API refused these at publish while the worker silently used the default (or any number).
    ("EAP_WORKFLOW_MAX_LOOP_ITERATIONS", "abc"),
    ("EAP_WORKFLOW_MAX_LOOP_ITERATIONS", "1001"),
    ("EAP_WORKFLOW_MAX_STEP_EXECUTIONS", "0"),
    ("EAP_WORKFLOW_MAX_RUN_CONCURRENCY", "65"),
    ("EAP_WORKFLOW_MAX_DEPTH", "11"),
    ("EAP_WORKFLOW_MAX_RUN_SECONDS", "-1"),
    ("EAP_WORKFLOW_MAX_STEP_OUTPUT_BYTES", "32k"),
    ("EAP_WORKFLOW_MAX_CONTEXT_BYTES", "1_000"),
])
def test_a_run_never_reads_a_workflow_limit_the_start_would_refuse(monkeypatch, name, value) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(SettingsError, match=name):
        settings.validate("worker")
    if name != "EAP_WORKFLOW_MAX_DEPTH":
        with pytest.raises(SettingError, match=name):
            workflow_run.read_limits()


def test_recorded_limits_hold_the_declared_defaults_and_values(monkeypatch) -> None:
    _clear(monkeypatch)
    limits = workflow_run.read_limits()
    assert limits["max_loop_iterations"] == 100 and limits["max_run_seconds"] == 14 * 24 * 3600
    assert limits["hour_seconds"] == 3600.0 and limits["max_step_output_bytes"] == 32 * 1024
    monkeypatch.setenv("EAP_WORKFLOW_MAX_LOOP_ITERATIONS", " 7 ")
    monkeypatch.setenv("EAP_WORKFLOW_HOUR_SECONDS", "0.01")
    limits = workflow_run.read_limits()
    assert limits["max_loop_iterations"] == 7
    assert limits["hour_seconds"] == 0.1  # the floor stays
    assert capabilities.read_approval_timing()["hour_seconds"] == 0.1


@pytest.mark.parametrize("value", ["0", "10081", "nonsense"])
def test_mcp_idle_minutes_has_one_rule(monkeypatch, value) -> None:
    _clear(monkeypatch)
    monkeypatch.delenv("EAP_MCP_RUNTIME_SWEEP_SCHEDULE", raising=False)  # the test session switches it off
    monkeypatch.setenv("EAP_MCP_IDLE_MINUTES", value)
    with pytest.raises(mcp_runtime_sweep.RuntimeSweepConfigError, match="EAP_MCP_IDLE_MINUTES"):
        mcp_runtime_sweep.RuntimeSweepConfig.from_env()
    with pytest.raises(SettingError, match="from 1 to 10080"):
        mcp_runtime_sweep.idle_minutes()
    with pytest.raises(ValueError, match="EAP_MCP_IDLE_MINUTES"):
        _start()


@pytest.mark.parametrize("value", ["5MB", "0", "-1"])
def test_the_text_document_cap_is_not_silently_defaulted(monkeypatch, value) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("EAP_KB_MAX_DOCUMENT_BYTES", value)
    with pytest.raises(SettingError, match="EAP_KB_MAX_DOCUMENT_BYTES"):
        kb_source_sync._text_cap()
    with pytest.raises(ValueError, match="EAP_KB_MAX_DOCUMENT_BYTES"):
        _start()


def test_the_ingest_budget_has_the_api_rule(monkeypatch) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("EAP_KB_MAX_INGEST_TOKENS", "1_000")
    with pytest.raises(SettingError, match="EAP_KB_MAX_INGEST_TOKENS"):
        kb_ingest.max_ingest_tokens()


def test_the_history_cap_is_checked_at_start_not_in_a_step(monkeypatch) -> None:
    _clear(monkeypatch)
    assert workflow.max_history_bytes() == 1_000_000
    monkeypatch.setenv("EAP_MAX_HISTORY_BYTES", "1MB")
    with pytest.raises(ValueError, match="EAP_MAX_HISTORY_BYTES"):
        _start()


def test_a_blank_provider_key_is_no_key(monkeypatch) -> None:
    """The API's model discovery skipped a blank value; the worker sent it."""
    _clear(monkeypatch)
    monkeypatch.delenv("LITELLM_API_KEY", raising=False)
    monkeypatch.setenv("EAP_LITELLM_API_KEY", "  ")
    monkeypatch.setenv("LITELLM_API_KEY", " fake-key\n")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", " ")
    monkeypatch.setenv("EAP_CLOUDFLARE_API_TOKEN", "fake-token")
    monkeypatch.setenv("EAP_LITELLM_BASE_URL", " ")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://gateway.test ")
    configured = WorkerSettings.from_env()
    assert configured.litellm_api_key == "fake-key"
    assert configured.cloudflare_api_token == "fake-token"
    assert configured.litellm_base_url == "http://gateway.test"


def test_the_declared_defaults_are_the_workers_own() -> None:
    from eap_worker import config, executor_takeover, retention, run_subscriptions, schedule_tick

    expected = {
        "EAP_RUN_QUEUE_WORKER_CONCURRENCY": config.DEFAULT_RUN_QUEUE_WORKER_CONCURRENCY,
        "EAP_RUN_QUEUE_TENANT_CONCURRENCY": config.DEFAULT_RUN_QUEUE_TENANT_CONCURRENCY,
        "EAP_WORKER_DB_POOL_SIZE": config.DEFAULT_APP_DB_POOL.pool_size,
        "EAP_WORKER_DB_MAX_OVERFLOW": config.DEFAULT_APP_DB_POOL.max_overflow,
        "EAP_WORKER_DB_POOL_TIMEOUT_SECONDS": config.DEFAULT_APP_DB_POOL.pool_timeout,
        "EAP_SCHEDULE_TICK_DB_POOL_SIZE": config.DEFAULT_SCHEDULE_TICK_POOL.pool_size,
        "EAP_SCHEDULE_TICK_DB_MAX_OVERFLOW": config.DEFAULT_SCHEDULE_TICK_POOL.max_overflow,
        "EAP_DBOS_SYS_POOL_SIZE": config.DEFAULT_DBOS_SYS_POOL_SIZE,
        "EAP_WORKER_DBOS_CLIENT_POOL_SIZE": config.DEFAULT_DBOS_CLIENT_POOL_SIZE,
        "EAP_EXECUTOR_HEARTBEAT_SECONDS": executor_takeover.DEFAULT_HEARTBEAT_SECONDS,
        "EAP_EXECUTOR_STALE_SECONDS": executor_takeover.DEFAULT_STALE_SECONDS,
        "EAP_EXECUTOR_SWEEP_SECONDS": executor_takeover.DEFAULT_SWEEP_SECONDS,
        "EAP_SCHEDULE_TICK": schedule_tick.DEFAULT_SCHEDULE,
        "EAP_RUN_SUBSCRIPTIONS_TICK": run_subscriptions.DEFAULT_SCHEDULE,
        "EAP_RUN_SUBSCRIPTION_MAX_PER_HOUR": run_subscriptions.DEFAULT_MAX_PER_HOUR,
        "EAP_RUN_SUBSCRIPTION_MAX_DEPTH": run_subscriptions.DEFAULT_MAX_DEPTH,
        "EAP_MODEL_REQUEST_TIMEOUT_S": config.DEFAULT_MODEL_TIMEOUT_S,
    }
    expected.update(dict(config.WORKFLOW_LOOP_LIMIT_DEFAULTS.values()))
    assert {name: settings.default(name) for name in expected} == expected
    assert retention.MAX_RETENTION_DAYS == settings.declared("EAP_MEMORY_RETENTION_DAYS").maximum
