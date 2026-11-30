"""Which database errors are worth another attempt: the one classifier the worker's retries use.

Transient: a serialization failure or deadlock, a lost or refused connection (SQLSTATE class 08, a server shutting
down or starting, too many connections, or a driver error with no SQLSTATE at all), an exhausted connection pool, and
PgBouncer's `query_wait_timeout`. Everything else (constraint, schema, data and statement errors, a statement timeout,
a full disk, any error that is not the database's) is permanent: a retry would only repeat it.

A transient error does not say whether the statement committed, so only an idempotent write may be retried.
"""

from __future__ import annotations

import psycopg
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeout

TRANSIENT_SQLSTATES = frozenset(
    {
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
        "53300",  # too_many_connections
        "57P01",  # admin_shutdown
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now
    }
)
CONNECTION_SQLSTATE_CLASS = "08"
POOLER_WAIT_TIMEOUT = "query_wait_timeout"


def is_transient(exc: BaseException | None) -> bool:
    """Whether `exc`, or what it was raised `from`, is a transient database error. An error that merely happened while
    another one was handled (`__context__`) is judged on its own."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, PoolTimeout):
            return True
        if isinstance(exc, DBAPIError):
            connection_class = isinstance(exc, (OperationalError, InterfaceError))
            if exc.connection_invalidated or _driver_transient(exc.orig, connection_class):
                return True
        elif isinstance(exc, psycopg.Error):
            if _driver_transient(exc, isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))):
                return True
        exc = exc.__cause__
    return False


def _driver_transient(error: BaseException | None, connection_class: bool) -> bool:
    """`connection_class`: raised as the DB-API's OperationalError or InterfaceError."""
    if isinstance(error, psycopg.Error) and POOLER_WAIT_TIMEOUT in str(error):
        return True
    sqlstate = getattr(error, "sqlstate", None)
    if sqlstate:
        return sqlstate in TRANSIENT_SQLSTATES or sqlstate.startswith(CONNECTION_SQLSTATE_CLASS)
    return connection_class


__all__ = ["TRANSIENT_SQLSTATES", "is_transient"]
