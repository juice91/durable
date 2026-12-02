"""Pins the private DBOS interfaces the worker relies on (see eap_worker.dbos_private).

DB-free. If one fails after a DBOS upgrade, the message names the symbol and the code to change; fix that code,
then run the recovery suite (apps/worker/README.md, "Upgrading DBOS")."""

from __future__ import annotations

import importlib
import inspect
import threading

import pytest
from dbos import DBOS

from eap_worker import dbos_private


def _resolve(dotted: str):
    parts = dotted.split(".")
    for i in range(len(parts) - 1, 0, -1):
        try:
            obj = importlib.import_module(".".join(parts[:i]))
        except ImportError:
            continue
        for name in parts[i:]:
            obj = getattr(obj, name)
        return obj
    raise ImportError(dotted)


def _fail(symbol: str, where: str, what: str) -> None:
    pytest.fail(f"private DBOS interface changed: {symbol} {what}; used by {where}. Update that code.")


@pytest.mark.parametrize(("symbol", "why", "where"), dbos_private.PRIVATE_SYMBOLS)
def test_symbol_exists(symbol: str, why: str, where: str) -> None:
    if symbol.endswith("DBOS._active_workflows_set"):
        return  # an instance attribute: checked below on a real object
    try:
        _resolve(symbol)
    except (ImportError, AttributeError) as exc:
        _fail(symbol, where, f"is gone ({exc}); it was used to: {why}")


def test_active_workflows_registry_shape() -> None:
    where = "eap_worker.run_queue"
    cls = dbos_private.ActiveWorkflowById
    sym = "dbos._core.ActiveWorkflowById"
    inst = cls()
    if not hasattr(inst._lock, "acquire") or not isinstance(inst._m, dict):
        _fail(sym, where, "no longer has a `_lock` and a dict `_m`")
    params = inspect.signature(cls.add).parameters
    for name in ("key", "queue_name", "queue_partition_key"):
        if name not in params:
            _fail(sym + ".add", where, f"lost parameter {name!r}")
    if len(inspect.signature(cls._remove).parameters) != 3:
        _fail(sym + "._remove", where, "no longer takes (key, bucket)")
    for name in ("count_for_queue", "count_for_partition", "activeList"):
        if not callable(getattr(cls, name, None)):
            _fail(f"{sym}.{name}", where, "is gone")
    entry = inst.add("wf", "q", None)
    assert inst._m == {"wf": [("q", None)]}, "the registry's bucket layout changed: eap_worker.run_queue reads _m"
    assert inst.count_for_queue("q") == 1
    assert inst.count_for_partition("q", None) == 1
    del entry  # released by the entry's own lifecycle where DBOS does it; here only the shape matters
    assert isinstance(inst._lock, type(threading.Lock()))


def test_dbos_holds_the_registry_the_worker_replaces() -> None:
    # DBOS.__init__ builds it; read the source rather than start an engine (no database here).
    source = inspect.getsource(DBOS)
    if "self._active_workflows_set: ActiveWorkflowById = ActiveWorkflowById()" not in source:
        _fail(
            "dbos._dbos.DBOS._active_workflows_set",
            "eap_worker.run_queue.install",
            "is no longer created as an exact ActiveWorkflowById in DBOS.__init__ (install() refuses any other type)",
        )


def test_recover_pending_workflows_signature() -> None:
    sym, where = "DBOS._recover_pending_workflows", "eap_worker.executor_takeover.dbos_recover"
    raw = inspect.getattr_static(DBOS, "_recover_pending_workflows", None)
    if not isinstance(raw, classmethod):
        _fail(sym, where, "is no longer a classmethod")
    params = list(inspect.signature(DBOS._recover_pending_workflows).parameters)
    if params[:1] != ["executor_ids"]:
        _fail(sym, where, f"no longer takes executor_ids first (has {params})")


def test_cancel_errors_hierarchy() -> None:
    from dbos._error import (
        DBOSAwaitedWorkflowCancelledError,
        DBOSBaseException,
        DBOSException,
        DBOSWorkflowCancelledError,
        DBOSWorkflowConflictIDError,
    )

    where = "eap_worker.workflow_run, agent_tools, workflow_tools, observational"
    # An ordinary `except Exception` must catch a failed wait on a child; the control-flow errors must not be Exception.
    if not issubclass(DBOSAwaitedWorkflowCancelledError, Exception):
        _fail("DBOSAwaitedWorkflowCancelledError", where, "is no longer an Exception")
    if not issubclass(DBOSAwaitedWorkflowCancelledError, DBOSException):
        _fail("DBOSAwaitedWorkflowCancelledError", where, "is no longer a DBOSException")
    for cls in (DBOSWorkflowCancelledError, DBOSWorkflowConflictIDError):
        if issubclass(cls, Exception) or not issubclass(cls, DBOSBaseException):
            _fail(cls.__name__, where, "changed base class (it is a BaseException the worker re-raises)")
    for cls in (DBOSAwaitedWorkflowCancelledError, DBOSWorkflowCancelledError, DBOSWorkflowConflictIDError):
        if cls is not getattr(dbos_private, cls.__name__):
            _fail(cls.__name__, where, "is not the class eap_worker.dbos_private exports")


def test_serializer_and_otel_carrier() -> None:
    from dbos._context import OTEL_CARRIER_ATTRIBUTE
    from dbos._serialization import DBOSDefaultSerializer

    from eap_observability import DBOS_OTEL_CARRIER_ATTRIBUTE

    assert OTEL_CARRIER_ATTRIBUTE == DBOS_OTEL_CARRIER_ATTRIBUTE, (
        "dbos._context.OTEL_CARRIER_ATTRIBUTE changed: update eap_observability.DBOS_OTEL_CARRIER_ATTRIBUTE"
    )
    assert hasattr(DBOSDefaultSerializer, "serialize") and hasattr(DBOSDefaultSerializer, "deserialize"), (
        "dbos._serialization.DBOSDefaultSerializer changed: worker_tests/test_tool_run_errors.py uses it"
    )
