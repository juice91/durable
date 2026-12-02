"""The statement timeout of one transaction (`SET LOCAL`, as a call that binds its value)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select


def set_local_statement_timeout(session: Any, milliseconds: int) -> None:
    """`SET LOCAL statement_timeout` on a Session or Connection: it ends with the current transaction."""
    session.execute(select(func.set_config("statement_timeout", str(int(milliseconds)), True)))
