"""`python -m eap_worker`: launch DBOS (recovering this executor's pending runs) and serve the queue."""

from __future__ import annotations

import logging
import signal
import sys
import threading

from eap_observability import shutdown_telemetry

from eap_worker.app import launch, shutdown
# Registers eap.cancel_reconcile and its steps before DBOS.launch() (loops D12 step 4, LP.8).
from eap_worker import cancel_reconcile
# Registers eap.schedule_tick (parity round 2, Task 5).
from eap_worker import schedule_tick
# Registers eap.external_run_sweep (deadlines of external agents' runs).
from eap_worker import external_run_sweep
# Registers eap.run_subscriptions (a finished run wakes a subscribed agent).
from eap_worker import run_subscriptions
# Registers eap.agent_messages (a message to a finished child run wakes it).
from eap_worker import agent_messages
# Registers eap.stranded_runs (a run whose workflow is gone is finished).
from eap_worker import stranded_runs


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        logging.getLogger("eap_worker").info("signal %s: shutting down", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    # An invalid EAP_CANCEL_RECONCILE_* setting fails here, before DBOS launches or recovers anything.
    reconcile_config = cancel_reconcile.ReconcileConfig.from_env()
    tick_config = schedule_tick.ScheduleTickConfig.from_env()  # an invalid EAP_SCHEDULE_TICK fails here too
    sweep_config = external_run_sweep.ExternalSweepConfig.from_env()
    subscription_config = run_subscriptions.RunSubscriptionConfig.from_env()
    messages_config = agent_messages.AgentMessagesConfig.from_env()
    stranded_config = stranded_runs.StrandedRunsConfig.from_env()
    settings = launch()
    # Every worker of the current version applies the same schedule (an upsert by name); one workflow runs per tick.
    if settings.is_current:
        cancel_reconcile.apply_cancel_reconcile_schedule(reconcile_config)
        schedule_tick.apply_schedule_tick(tick_config)
        external_run_sweep.apply_external_sweep_schedule(sweep_config)
        run_subscriptions.apply_run_subscription_schedule(subscription_config)
        agent_messages.apply_agent_messages_schedule(messages_config)
        stranded_runs.apply_stranded_runs_schedule(stranded_config)
    logging.getLogger("eap_worker").info(
        "eap-worker ready: executor_id=%s app_version=%s schema=%s",
        settings.executor_id,
        settings.app_version,
        settings.dbos_system_schema,
    )
    print("EAP_WORKER_READY", flush=True)
    stop.wait()
    shutdown()
    shutdown_telemetry()  # flush the last spans and log records
    return 0


if __name__ == "__main__":
    sys.exit(main())
