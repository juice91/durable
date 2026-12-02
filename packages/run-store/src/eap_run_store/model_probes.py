"""What a probe found a model takes as input (0061_model_capability_probes). All SQL of it.

One row per model id (`provider:name`) and capability ("image"), shared by every tenant: a probe asks the platform's
own provider, so the answer is the same for all. A row holds the latest attempt (`attempted_at`, `outcome`,
`error_code`), the last conclusive answer (`supported`, `verdict_at`; an `error` attempt leaves it) and the claim of
the process probing it now (`claimed_until`), so several processes never probe one model at once.

`error_code` is a short fixed word (`timeout`, `http_503`): never what a provider answered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Boolean, CheckConstraint, DateTime, PrimaryKeyConstraint, String, select, text
from sqlalchemy.orm import Mapped, mapped_column, sessionmaker

from eap_run_store.store import Base

PROBE_OUTCOMES = ("ok", "wrong", "refused", "error")
_ERROR_CODE = re.compile(r"^[a-z0-9_]{1,40}$")

# One statement, so two processes cannot both claim: the update runs under the row's lock and sees the other's claim.
_CLAIM = text(
    "INSERT INTO model_capability_probes AS p (model_id, capability, claimed_until)"
    " VALUES (:model, :capability, now() + make_interval(secs => :lease))"
    " ON CONFLICT (model_id, capability) DO UPDATE SET claimed_until = excluded.claimed_until"
    " WHERE (p.claimed_until IS NULL OR p.claimed_until < now())"
    " AND (CAST(:force AS boolean) OR p.attempted_at IS NULL"
    "  OR p.attempted_at < now() - make_interval(secs =>"
    "     CASE WHEN p.outcome = 'error' THEN :retry ELSE :max_age END))"
    " RETURNING model_id"
)
_RELEASE = text(
    "UPDATE model_capability_probes SET claimed_until = NULL WHERE model_id = :model AND capability = :capability"
)
_RECORD = text(
    "INSERT INTO model_capability_probes AS p"
    " (model_id, capability, attempted_at, outcome, error_code, supported, verdict_at)"
    " VALUES (:model, :capability, now(), :outcome, :error_code, CAST(:supported AS boolean),"
    "  CASE WHEN CAST(:supported AS boolean) IS NULL THEN NULL ELSE now() END)"
    " ON CONFLICT (model_id, capability) DO UPDATE SET attempted_at = excluded.attempted_at,"
    " outcome = excluded.outcome, error_code = excluded.error_code,"
    " supported = COALESCE(excluded.supported, p.supported),"
    " verdict_at = COALESCE(excluded.verdict_at, p.verdict_at), claimed_until = NULL"
)


class ModelCapabilityProbeModel(Base):
    __tablename__ = "model_capability_probes"

    model_id: Mapped[str] = mapped_column("model_id", String, nullable=False)
    capability: Mapped[str] = mapped_column("capability", String, nullable=False)
    attempted_at: Mapped[datetime | None] = mapped_column("attempted_at", DateTime(timezone=True), nullable=True)
    outcome: Mapped[str | None] = mapped_column("outcome", String, nullable=True)
    error_code: Mapped[str | None] = mapped_column("error_code", String, nullable=True)
    supported: Mapped[bool | None] = mapped_column("supported", Boolean, nullable=True)
    verdict_at: Mapped[datetime | None] = mapped_column("verdict_at", DateTime(timezone=True), nullable=True)
    claimed_until: Mapped[datetime | None] = mapped_column("claimed_until", DateTime(timezone=True), nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("model_id", "capability", name="model_capability_probes_pkey"),
        CheckConstraint("outcome IN ('ok', 'wrong', 'refused', 'error')", name="ck_model_capability_probes_outcome"),
        CheckConstraint("(supported IS NULL) = (verdict_at IS NULL)", name="ck_model_capability_probes_verdict"),
    )


@dataclass(frozen=True)
class ProbeVerdict:
    """The last conclusive answer of a model's probe."""

    supported: bool
    probed_at: datetime


@dataclass(frozen=True)
class ProbeRow:
    attempted_at: datetime | None
    outcome: str | None
    error_code: str | None
    supported: bool | None
    verdict_at: datetime | None


class ModelProbeStore:
    def __init__(self, engine) -> None:
        self._sessions = sessionmaker(engine, expire_on_commit=False)

    def claim(
        self, model_id: str, capability: str, *, max_age: timedelta | None, retry_after: timedelta, lease: timedelta
    ) -> bool:
        """Take the model's probe for `lease` when it is due and nobody holds it. Due: never attempted, its last
        attempt older than `max_age` (`retry_after`, the shorter of the two, when it ended in an error), or
        `max_age` None (forced)."""
        age = (max_age or timedelta()).total_seconds()
        with self._sessions.begin() as session:
            return session.execute(_CLAIM, {
                "model": model_id, "capability": capability, "lease": lease.total_seconds(), "force": max_age is None,
                "max_age": age, "retry": min(retry_after.total_seconds(), age),
            }).first() is not None

    def release(self, model_id: str, capability: str) -> None:
        """Give a claim up without recording anything (the probe did not run)."""
        with self._sessions.begin() as session:
            session.execute(_RELEASE, {"model": model_id, "capability": capability})

    def record(self, model_id: str, capability: str, outcome: str, error_code: str | None = None) -> None:
        """Record an attempt and end its claim. `ok` says the model takes the input, `wrong` and `refused` that it
        does not, `error` nothing (the last verdict stays). ValueError for anything but the fixed words."""
        if outcome not in PROBE_OUTCOMES:
            raise ValueError(f"unknown probe outcome {outcome!r}")
        if error_code is not None and not _ERROR_CODE.fullmatch(error_code):
            raise ValueError("an error code is a short word, never what a provider answered")
        supported = None if outcome == "error" else outcome == "ok"
        with self._sessions.begin() as session:
            session.execute(_RECORD, {
                "model": model_id, "capability": capability, "outcome": outcome, "error_code": error_code,
                "supported": supported,
            })

    def get(self, model_id: str, capability: str) -> ProbeRow | None:
        with self._sessions() as session:
            row = session.get(ModelCapabilityProbeModel, (model_id, capability))
            if row is None:
                return None
            return ProbeRow(row.attempted_at, row.outcome, row.error_code, row.supported, row.verdict_at)

    def verdict(self, model_id: str, capability: str) -> ProbeVerdict | None:
        row = self.get(model_id, capability)
        if row is None or row.supported is None or row.verdict_at is None:
            return None
        return ProbeVerdict(row.supported, row.verdict_at)

    def verdicts(self, capability: str) -> dict[str, ProbeVerdict]:
        """Every model with a verdict for this capability."""
        m = ModelCapabilityProbeModel
        query = select(m.model_id, m.supported, m.verdict_at).where(m.capability == capability, m.verdict_at.is_not(None))
        with self._sessions() as session:
            return {model_id: ProbeVerdict(supported, at) for model_id, supported, at in session.execute(query)}
