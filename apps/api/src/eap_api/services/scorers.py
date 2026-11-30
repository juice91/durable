"""Reusable scorers and scoring on demand: the business logic behind eap_api.routes.scorers.

Scorers are tenant-scoped named evaluators; an agent has at most 10 attached (the store enforces it).
Scoring a finished run asks the worker (`launch_score`) to append one `score` event per scorer.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from eap_api.models import AgentModel
from eap_api.ports import RunLauncher
from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.services.errors import Conflict, InvalidInput, NotFound, Unavailable
from eap_processors import Re2PatternError, compile_re2
from eap_run_store.score_budget import JudgeBudgetStore, day_start
from eap_run_store.scorers import (  # noqa: F401 - the limits are re-exported for the routes' request models
    SCORER_DESCRIPTION_MAX_CHARS,
    SCORER_NAME_MAX_CHARS,
    ScorerLimitExceeded,
    ScorerNameConflict,
    ScorerNotFound,
    ScorerStore,
)
from eap_schemas.models_policy import ModelNotAllowed, ModelPolicy
from eap_schemas.scorers import ScorerInvalid, judge_budget_from_env, validate_scorer_evaluator

SCORER_NOT_FOUND = "Scorer not found"
AGENT_NOT_FOUND = "Agent not found"
NAME_IN_USE = "a scorer with this name already exists"
LIMIT_REACHED = "the agent already has the maximum number of scorers"
REGEX_INVALID = "pattern is not valid RE2 syntax or is too complex"
RUN_NOT_FOUND = "Run not found"
RUN_NOT_FINISHED = "run_not_finished"
ALREADY_SCORED = "already_scored"
MAX_SCORE_SCORERS = 8
SCORE_START_FAILED = "scoring could not be started; retry"


def validate_evaluator(evaluator: Any) -> dict[str, Any]:
    """The validated evaluator, or InvalidInput naming the path with a fixed message."""
    try:
        spec = validate_scorer_evaluator(evaluator)
    except ScorerInvalid as exc:
        raise InvalidInput(f"{exc.path}: {exc.reason}") from None
    if spec["kind"] == "llm_judge":
        model = spec["model"]
        if not ModelPolicy.from_env().allows(model["provider"], model["name"]):
            raise InvalidInput(f"evaluator.model: {ModelNotAllowed(model['provider'], model['name'])}")
    if spec["kind"] == "regex":
        try:
            compile_re2(spec["pattern"], allow_empty_match=True)
        except Re2PatternError:
            raise InvalidInput(f"evaluator.pattern: {REGEX_INVALID}") from None
    return spec


def _usd(value: Decimal) -> str:
    """An amount without the column's trailing zeros ("0", "0.0125")."""
    return format(value.normalize(), "f")


@dataclass(frozen=True)
class ScoreOutcome:
    """The scorers queued for a run and the requested ones that already had a score event."""

    run_id: uuid.UUID
    scorer_ids: list[str]
    already_scored: list[str]


class ScorerService(AccessBound):
    """Scorers of one tenant at a time (every method takes the tenant id).

    The scorer library is tenant configuration: any member reads it, editors change it (`read` / `write` on the tenant).
    Attaching one to an agent is `edit` on the agent, scoring a run `run` on the run's agent or workflow."""

    def __init__(
        self, store: ScorerStore, db: Session, run_store: Any, launcher: RunLauncher, access: Access | None = None
    ) -> None:
        self.store = store
        self.db = db
        self.run_store = run_store
        self.launcher = launcher
        self._access = access  # None: no caller to check

    def _agent(self, tenant_id: str, agent_id: uuid.UUID, action: str = "read") -> None:
        found = (
            self.db.query(AgentModel.id)
            .filter(AgentModel.id == str(agent_id), AgentModel.tenant_id == tenant_id)
            .first()
        )
        if found is None:
            raise NotFound(AGENT_NOT_FOUND)
        acl.require(self._access, action, "agent", str(agent_id))

    # ------------------------------------------------------------------------ scorers

    def create(self, tenant_id: str, name: str, evaluator: Any, description: str | None) -> Any:
        acl.require(self._access, "write", "tenant", None)
        spec = validate_evaluator(evaluator)
        try:
            return self.store.create(tenant_id, name, spec, description)
        except ScorerNameConflict:
            raise Conflict(NAME_IN_USE) from None

    def list(self, tenant_id: str) -> list[Any]:
        acl.require(self._access, "read", "tenant", None)
        return self.store.list(tenant_id)

    def get(self, tenant_id: str, scorer_id: uuid.UUID) -> Any:
        acl.require(self._access, "read", "tenant", None)
        try:
            return self.store.get(tenant_id, scorer_id)
        except ScorerNotFound:
            raise NotFound(SCORER_NOT_FOUND) from None

    def update(
        self, tenant_id: str, scorer_id: uuid.UUID, *, name: str | None, description: str | None,
        set_description: bool, evaluator: Any, expected_revision: int | None,
    ) -> Any:
        """Change a scorer; `evaluator` None keeps it. A stale `expected_revision` raises the store's
        RevisionMismatch."""
        acl.require(self._access, "write", "tenant", None)
        spec = validate_evaluator(evaluator) if evaluator is not None else None
        try:
            return self.store.update(
                tenant_id, scorer_id, name=name, description=description, set_description=set_description,
                evaluator=spec, expected_revision=expected_revision,
            )
        except ScorerNotFound:
            raise NotFound(SCORER_NOT_FOUND) from None
        except ScorerNameConflict:
            raise Conflict(NAME_IN_USE) from None

    def delete(self, tenant_id: str, scorer_id: uuid.UUID) -> None:
        acl.require(self._access, "write", "tenant", None)
        try:
            self.store.delete(tenant_id, scorer_id)
        except ScorerNotFound:
            raise NotFound(SCORER_NOT_FOUND) from None

    def judge_budget(self, tenant_id: str) -> dict[str, Any]:
        """The daily limit on live LLM-judge calls and cost (the deployment's, per tenant) and the
        tenant's use since UTC midnight."""
        acl.require(self._access, "read", "tenant", None)
        budget = judge_budget_from_env()
        used = JudgeBudgetStore(self.store.engine).today(tenant_id)
        cost = budget.daily_cost_usd
        return {
            "daily_call_limit": budget.daily_calls,
            "daily_cost_limit_usd": None if cost is None else format(cost, "f"),
            "calls_today": used.calls,
            "cost_today_usd": _usd(used.cost_usd),
            "resets_at": (day_start() + timedelta(days=1)).isoformat(),
        }

    # ------------------------------------------------------------------------ attachments

    def attached_to_agent(self, tenant_id: str, agent_id: uuid.UUID) -> list[Any]:
        self._agent(tenant_id, agent_id)
        return self.store.attached_to_agent(tenant_id, agent_id)

    def attach(
        self, tenant_id: str, agent_id: uuid.UUID, scorer_id: uuid.UUID, sampling_rate: Decimal
    ) -> list[Any]:
        """Attach a scorer to the agent (at most 10 per agent: Conflict); the agent's attached scorers."""
        self._agent(tenant_id, agent_id, "edit")
        try:
            self.store.attach(tenant_id, agent_id, scorer_id, sampling_rate)
        except ScorerNotFound:
            raise NotFound(SCORER_NOT_FOUND) from None
        except ScorerLimitExceeded:
            raise Conflict(LIMIT_REACHED) from None
        return self.store.attached_to_agent(tenant_id, agent_id)

    def detach(self, tenant_id: str, agent_id: uuid.UUID, scorer_id: uuid.UUID) -> None:
        self._agent(tenant_id, agent_id, "edit")
        self.store.detach(tenant_id, agent_id, scorer_id)

    # ------------------------------------------------------------------------ score on demand

    def _already_scored(self, tenant_id: str, run_id: uuid.UUID, scorer_ids: list[str]) -> set[str]:
        """The scorer ids that already have a `score:{id}` event on the run."""
        keys = {f"score:{s}": s for s in scorer_ids}
        rows = self.db.execute(
            text("SELECT event_key FROM execution_events WHERE tenant_id = :t AND run_id = :r AND event_key = ANY(:k)"),
            {"t": tenant_id, "r": str(run_id), "k": list(keys)},
        )
        return {keys[r[0]] for r in rows}

    def score_run(self, tenant_id: str, run_id: uuid.UUID, scorer_ids: list[uuid.UUID]) -> ScoreOutcome:
        """Score a finished run with the scorers now: enqueue the worker's scoring unless every requested
        scorer already has its event (first write wins; then `scorer_ids` of the outcome is empty).
        NotFound for another tenant's run or scorer; Conflict `run_not_finished` unless the run is
        completed or skipped (a failed or cancelled run has no answer to score); Unavailable when the
        enqueue failed (nothing was recorded; the caller may retry)."""
        run = self.run_store.get_run(tenant_id, run_id)
        if run is None:
            raise NotFound(RUN_NOT_FOUND)
        if run.get("workflow_id") is not None:
            acl.require(self._access, "run", "workflow", str(run["workflow_id"]))
        elif run.get("agent_id") is not None:
            acl.require(self._access, "run", "agent", str(run["agent_id"]))
        else:
            acl.require(self._access, "write", "tenant", None)
        if run["status"] not in ("completed", "skipped"):
            raise Conflict(RUN_NOT_FINISHED)
        requested = list(dict.fromkeys(str(s) for s in scorer_ids))
        for scorer_id in requested:
            try:
                self.store.get(tenant_id, scorer_id)
            except ScorerNotFound:
                raise NotFound(SCORER_NOT_FOUND) from None
        done = self._already_scored(tenant_id, run_id, requested)
        already = [s for s in requested if s in done]
        queued = [s for s in requested if s not in done]
        if not queued:
            return ScoreOutcome(run_id, [], already)
        try:
            self.launcher.launch_score(run_id=run_id, tenant_id=tenant_id, scorer_ids=queued)
        except Exception:  # noqa: BLE001 - nothing was recorded; the caller may retry
            raise Unavailable(SCORE_START_FAILED) from None
        return ScoreOutcome(run_id, queued, already)
