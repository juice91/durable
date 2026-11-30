"""The quiesced restore: `python -m eap_worker.restore_quiesce`.

    enter    after the databases were restored and before any worker starts: mark the platform quiesced, cancel every
             unfinished DBOS workflow, flag the unfinished runs needs_attention, pause schedules and subscriptions, drop
             undelivered agent messages; print the report. Safe to repeat.
    status   print whether the platform is quiesced, and the report.
    release  end the quiesce: workers may start, the API takes changes, and the paused schedules and subscriptions go on
             from now (--keep-schedules-paused leaves the schedules off).

While quiesced the worker refuses to start (`refuse_while_quiesced`) and the API refuses changes. Reads
EAP_DATABASE_URL, EAP_DBOS_URL and EAP_DBOS_SYSTEM_SCHEMA, as the worker does. Prints ids and counts, never content.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine

from eap_run_store import RestoreQuiesceStore
from eap_worker.config import WorkerSettings

# Every DBOS status a worker would still act on.
UNFINISHED = ["PENDING", "ENQUEUED", "DELAYED", "SUSPENDED"]


class RestoreQuiescedError(RuntimeError):
    def __str__(self) -> str:
        return (
            "the platform is quiesced after a restore: no worker may start. Read the report, then release it "
            "(deploy/scripts/restore.sh release, or python -m eap_worker.restore_quiesce release)"
        )


def refuse_while_quiesced(engine: Engine) -> None:
    if RestoreQuiesceStore(engine).active() is not None:
        raise RestoreQuiescedError()


def _cancel_workflows(settings: WorkerSettings, store: RestoreQuiesceStore, quiesce_id: int) -> None:
    from dbos import DBOSClient

    client = DBOSClient(
        system_database_url=settings.dbos_system_database_url, dbos_system_schema=settings.dbos_system_schema,
        retry_connection_errors=False,
    )
    try:
        found = client.list_workflows(status=UNFINISHED, load_input=False, load_output=False)
        if found:
            # Recorded first: a quiesce cut off after the cancel still reports them.
            store.record_workflows(quiesce_id, [
                {"workflow_id": w.workflow_id, "name": w.name, "status": w.status, "queue": w.queue_name,
                 "app_version": w.app_version}
                for w in found
            ])
            client.cancel_workflows([w.workflow_id for w in found])
        left = client.list_workflows(status=UNFINISHED, load_input=False, load_output=False)
        if left:
            raise RuntimeError(
                f"{len(left)} workflows are still unfinished after the cancel: is a worker running? Stop every worker "
                "and run the quiesce again"
            )
    finally:
        client.destroy()


def enter(settings: WorkerSettings, *, tenant_id: str | None = None) -> dict[str, Any]:
    """The report of the (new or repeated) quiesce. The platform is marked quiesced first, so whatever fails later
    leaves it closed. `tenant_id` narrows the application data (tests); the DBOS cancel is always everything."""
    engine = create_engine(settings.app_database_url)
    try:
        store = RestoreQuiesceStore(engine)
        quiesce_id = store.begin()
        _cancel_workflows(settings, store, quiesce_id)
        store.quiesce_data(quiesce_id, tenant_id=tenant_id)
        return store.active()["report"]  # type: ignore[index]
    finally:
        engine.dispose()


def status(settings: WorkerSettings) -> dict[str, Any]:
    engine = create_engine(settings.app_database_url)
    try:
        active = RestoreQuiesceStore(engine).active()
    finally:
        engine.dispose()
    if active is None:
        return {"quiesced": False}
    return {"quiesced": True, "entered_at": active["entered_at"].isoformat(), "report": active["report"]}


def release(settings: WorkerSettings, *, resume_schedules: bool = True) -> dict[str, Any] | None:
    from eap_worker.schedule_tick import next_fire

    engine = create_engine(settings.app_database_url)
    try:
        return RestoreQuiesceStore(engine).release(next_fire, resume_schedules=resume_schedules)
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eap_worker.restore_quiesce", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("enter")
    commands.add_parser("status")
    commands.add_parser("release").add_argument("--keep-schedules-paused", action="store_true")
    args = parser.parse_args(argv)
    settings = WorkerSettings.from_env()
    if args.command == "enter":
        report = enter(settings)
        print(json.dumps({"quiesced": True, "counts": {k: len(v) for k, v in report.items()}, "report": report},
                         indent=2))
    elif args.command == "status":
        print(json.dumps(status(settings), indent=2))
    else:
        released = release(settings, resume_schedules=not args.keep_schedules_paused)
        if released is None:
            print("Nothing to release: the platform is not quiesced.", file=sys.stderr)
            return 1
        print(json.dumps({"released": True, **released}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
