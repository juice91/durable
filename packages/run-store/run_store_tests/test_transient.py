"""`is_transient`: which database errors are worth another attempt."""

from __future__ import annotations

import pickle

import psycopg
import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from eap_run_store import RunNotFound, is_transient


def _wrapped(orig: Exception, cls: type[DBAPIError] = OperationalError, **kwargs) -> DBAPIError:
    return cls("SELECT 1", {}, orig, **kwargs)


@pytest.mark.parametrize(
    "orig",
    [
        psycopg.errors.SerializationFailure("could not serialize access"),
        psycopg.errors.DeadlockDetected("deadlock detected"),
        psycopg.errors.AdminShutdown("terminating connection due to administrator command"),
        psycopg.errors.CrashShutdown("terminating connection because of a crash"),
        psycopg.errors.CannotConnectNow("the database system is starting up"),
        psycopg.errors.TooManyConnections("sorry, too many clients already"),
        psycopg.errors.ConnectionFailure("connection failure"),
        # PgBouncer: SQLSTATE 08P01, and the same text on any other class.
        psycopg.errors.ProtocolViolation("query_wait_timeout"),
        psycopg.DatabaseError("query_wait_timeout"),
        # No SQLSTATE at all: the connection was lost or could not be made.
        psycopg.OperationalError("server closed the connection unexpectedly"),
        psycopg.OperationalError("connection to server failed: Connection refused"),
    ],
    ids=lambda e: type(e).__name__,
)
def test_transient_database_errors_wrapped_and_bare(orig):
    assert is_transient(orig)
    assert is_transient(_wrapped(orig))


def test_pool_timeout_invalidated_and_interface_errors_are_transient():
    assert is_transient(PoolTimeout("QueuePool limit of size 5 overflow 10 reached"))
    assert is_transient(_wrapped(Exception("gone"), DBAPIError, connection_invalidated=True))
    assert is_transient(_wrapped(psycopg.InterfaceError("the connection is closed"), InterfaceError))


@pytest.mark.parametrize(
    ("cls", "orig"),
    [
        (IntegrityError, psycopg.errors.UniqueViolation("duplicate key")),
        (ProgrammingError, psycopg.errors.UndefinedTable("relation does not exist")),
        # OperationalError classes that another attempt does not cure.
        (OperationalError, psycopg.errors.QueryCanceled("canceling statement due to statement timeout")),
        (OperationalError, psycopg.errors.DiskFull("could not extend file")),
    ],
    ids=lambda v: getattr(v, "__name__", type(v).__name__),
)
def test_permanent_database_errors_are_not_transient(cls, orig):
    assert not is_transient(_wrapped(orig, cls))
    assert not is_transient(orig)


def test_other_errors_are_not_transient():
    for exc in (ValueError("x"), RunNotFound("t", "r"), OSError("disk"), RuntimeError("query failed")):
        assert not is_transient(exc)


def test_an_explicit_cause_is_followed_and_an_incidental_context_is_not():
    lost = _wrapped(psycopg.OperationalError("server closed the connection unexpectedly"))
    try:
        raise RuntimeError("write failed") from lost
    except RuntimeError as exc:
        assert is_transient(exc)
    try:
        try:
            raise lost
        except OperationalError:
            raise KeyError("a bug in the handler")
    except KeyError as exc:
        assert not is_transient(exc)


def test_a_pickled_error_keeps_its_answer():
    """DBOS records a step's error and raises the copy on replay."""
    exc = _wrapped(psycopg.errors.SerializationFailure("could not serialize access"))
    assert is_transient(pickle.loads(pickle.dumps(exc)))
