"""Nearest neighbours over a partial HNSW index that every tenant shares: the transaction's index settings, and the
exact query for a small scope the index under-fills. Used by semantic recall (memory) and shared memory recall."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text

from eap_run_store.knowledge import HNSW_MAX_EF_SEARCH, HNSW_MAX_SCAN_TUPLES, MIN_EF_SEARCH

# A scope of at most this many matching rows is searched exactly when the index under-fills it.
EXACT_RECALL_MAX_ROWS = 20_000


def set_hnsw_settings(session, k: int, *, max_scan_tuples: int | None = None) -> None:
    """SET LOCAL equivalents (bindable): `hnsw.ef_search`, relaxed iterative scan and its tuple cap, reset when this
    transaction ends (safe behind a pooler in transaction mode)."""
    ef_search = min(HNSW_MAX_EF_SEARCH, max(MIN_EF_SEARCH, 4 * int(k)))
    cap = HNSW_MAX_SCAN_TUPLES if max_scan_tuples is None else max_scan_tuples
    session.execute(text("SELECT set_config('hnsw.ef_search', :v, true)"), {"v": str(ef_search)})
    session.execute(text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)"))
    session.execute(text("SELECT set_config('hnsw.max_scan_tuples', :v, true)"), {"v": str(int(cap))})


def nearest_with_exact_fallback(
    session, statements: tuple[str, str, str], params: Mapping[str, Any], *, max_exact_rows: int
) -> Sequence[Any]:
    """`statements` = (ANN query, the same query without the index, a count of the matching rows bounded by `:bound`);
    `params["k"]` is the ANN query's limit. The index is shared, so the ANN query can return fewer than `k` rows
    although more match (a small scope behind many nearer rows exhausts the scan; rows behind identical vectors can be
    unreachable at any limit). Then, when at most `max_exact_rows` rows match (and more than were returned), the exact
    query runs in the same transaction. A larger scope keeps the ANN result, and so does a full one."""
    sql, exact_sql, count_sql = statements
    rows = session.execute(text(sql), params).mappings().all()
    if len(rows) < params["k"] and max_exact_rows > 0:
        matching = session.execute(text(count_sql), {**params, "bound": max_exact_rows + 1}).scalar_one()
        if len(rows) < matching <= max_exact_rows:
            rows = session.execute(text(exact_sql), params).mappings().all()
    return rows
