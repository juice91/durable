"""Workflow runs: start a run of a published version, decide its approval and input steps, cancel a run.

The business logic behind routes/workflow_runs.py. A service method takes plain values (tenant and user ids,
the already-parsed body fields) and answers with a dict; refusals are `DefinitionError`s (eap_run_store), whose
bodies are what the API has always answered (list-valued `detail`, no `code` key, the recorded decision beside
a 409).

Cancel: `eap_api.services.run_cancel`.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from eap_api.services import access as acl
from eap_api.services.access import Access, AccessBound
from eap_api.ports import RunLauncher
from eap_api.services.agent_archive import archived_step_problems
from eap_api.services.run_cancel import (  # noqa: F401 - re-exported: the routes' constants
    ALREADY_ENDED_DETAIL,
    CANCEL_NOT_SUPPORTED,
    CANCEL_NOT_SUPPORTED_DETAIL,
    CANCEL_PENDING_DETAIL,
    CANCELLABLE_KINDS,
    RunCancelService,
)
from eap_api.services.runs import finished_for_good
from eap_api.services.workflow_inputs import input_schema_errors, non_finite_errors
from eap_api.services.workflows import WorkflowService
from eap_api.text_checks import MAX_REPORTED_ERRORS
from eap_api.workflows.models import WorkflowModel, WorkflowVersionModel
from eap_observability.context import current_trace_context
from eap_observability.redaction import log_failure
from eap_run_store import ENQUEUE_FAILED_ERROR, EventLog, RunActor, RunIdConflict, RunStore
from eap_run_store.definition_errors import (
    WORKFLOW_ARCHIVED_CODE,
    WORKFLOW_ARCHIVED_NEW_WORK,
    DefinitionConflict,
    refuse,
)
from eap_schemas.run_options import RunOptions
from eap_schemas.workflows import MAX_WORKFLOW_INPUT_BYTES, WorkflowSpec

log = logging.getLogger("eap_api")

NOT_WAITING_DETAIL = "step is not waiting for approval"  # raised by the approval service


def canonical_json(value: Any) -> str:
    # allow_nan=False: NaN/Infinity are not JSON (JSONB rejects them); non_finite_errors runs first.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def resume_data_errors(schema: dict[str, Any], value: Any) -> list[dict[str, Any]]:
    """`value` checked against an input step's resume_schema, as `input_schema_errors` does (an empty
    Registry; loc/keyword only, never jsonschema's message, which quotes the rejected value), at
    loc ["body", "data", ...]. Non-finite numbers are errors too."""
    import jsonschema
    from referencing import Registry

    found = [{**e, "loc": ["body", "data", *e["loc"][2:]]} for e in non_finite_errors(value)]
    try:
        cls = jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
        for err in sorted(cls(schema, registry=Registry()).iter_errors(value), key=lambda e: list(e.absolute_path))[
            :MAX_REPORTED_ERRORS
        ]:
            loc = ["body", "data", *[p if isinstance(p, int) else str(p)[:100] for p in err.absolute_path]]
            found.append({"loc": loc, "msg": f"does not satisfy the step's schema ('{err.validator}' keyword)",
                          "type": f"json_schema.{err.validator}"})
    except Exception:  # noqa: BLE001 - SchemaError, an unresolvable $ref, ...
        return [{"loc": ["body", "data"], "msg": "the step's schema could not be applied",
                 "type": "json_schema.invalid_schema"}]
    return found[:MAX_REPORTED_ERRORS]


class WorkflowRunService(AccessBound):
    def __init__(
        self, session: Session, run_store: RunStore, event_log: EventLog, launcher: RunLauncher,
        access: Access | None = None,
    ) -> None:
        self._db = session
        self._runs = run_store
        self._events = event_log
        self._launcher = launcher
        self._access = access  # None: no caller to check (see eap_api.services.access)

    def _authorize(self, run: dict[str, Any], action: str) -> None:
        """A workflow run is decided by the rights on its workflow (the model's `run` type inherits them)."""
        if run.get("workflow_id"):
            acl.require(self._access, action, "workflow", str(run["workflow_id"]))

    # ----------------------------------------------------------------------------- start

    def _workflow(self, tenant_id: str, workflow_id: uuid.UUID) -> WorkflowModel:
        workflow = (
            self._db.query(WorkflowModel)
            .filter(WorkflowModel.id == str(workflow_id), WorkflowModel.tenant_id == tenant_id)
            .first()
        )
        if workflow is None:
            raise refuse(404, "Workflow not found")
        if workflow.archived:
            raise DefinitionConflict(WORKFLOW_ARCHIVED_NEW_WORK, code=WORKFLOW_ARCHIVED_CODE)
        return workflow

    def _version_row(self, workflow: WorkflowModel, version: int | None) -> WorkflowVersionModel:
        query = self._db.query(WorkflowVersionModel).filter(
            WorkflowVersionModel.workflow_id == workflow.id, WorkflowVersionModel.tenant_id == workflow.tenant_id
        )
        if version is None:
            latest = query.with_entities(func.max(WorkflowVersionModel.version)).scalar()
            if latest is None:
                raise refuse(409, "Workflow has no published version")
            version = latest
        row = query.filter(WorkflowVersionModel.version == version).first()
        if row is None:
            raise refuse(404, "Version not found")
        return row

    def start(
        self,
        tenant_id: str,
        workflow_id: uuid.UUID,
        input: dict[str, Any],
        *,
        version: int | None = None,
        run_id: uuid.UUID | None = None,
        rerun_of: uuid.UUID | None = None,
        pause_after_each_step: bool = False,
        trigger_id: uuid.UUID | str | None = None,
        actor: RunActor | None = None,
    ) -> dict[str, Any]:
        """Run a published workflow version as a durable, tenant-scoped run; the 202 body (run id, status).

        404 unknown (or another tenant's, or archived) workflow, or unknown `version`; 409 no published
        version, or an agent step's agent is archived (naming the step); 422 input not valid for the
        version's input_schema (loc/msg/type only, never the input), a non-finite number anywhere in the
        input, input over 32 KiB as JSON, or the version points at something this tenant can no longer run;
        409 `run_id` already used by a different request. A retry with the same `run_id`, input and version
        answers again and re-enqueues. `trigger_id`: the inbound webhook trigger whose delivery starts the run. A failed hand-off is 503 and marks the run failed with
        ENQUEUE_FAILED_ERROR (if still queued); the same retry re-queues it. `actor`: who the run acts as, instead of
        the request's identity (an external client's run acts as its key, for nobody)."""
        acl.require(self._access, "run", "workflow", str(workflow_id))
        workflow = self._workflow(tenant_id, workflow_id)
        version_row = self._version_row(workflow, version)
        spec = WorkflowSpec.model_validate(version_row.spec)
        errors = non_finite_errors(input) or input_schema_errors(spec.input_schema, input)
        if errors:
            raise refuse(422, errors)  # type: ignore[arg-type]
        input_json = canonical_json(input)
        if len(input_json.encode("utf-8")) > MAX_WORKFLOW_INPUT_BYTES:
            raise refuse(422, f"input must be at most {MAX_WORKFLOW_INPUT_BYTES // 1024} KiB as JSON")
        run_store = self._runs.within(self._db)  # the request's connection: no second one from the pool
        if rerun_of is not None:
            original = run_store.get_run(tenant_id, rerun_of)
            if original is None or original["kind"] != "workflow" or original["workflow_id"] != str(workflow.id):
                raise refuse(404, "Run to repeat not found")
        # A retry of a recorded run (same run_id) gets the normal retry handling below (compared with the
        # row, then re-enqueued): the run already committed to its version, and the worker reports a step
        # whose agent was archived since as `agent_archived`. Only a new run is checked up front.
        recorded = run_id is not None and run_store.get_run(tenant_id, run_id) is not None
        if not recorded:
            archived = archived_step_problems(self._db, tenant_id, spec.steps)
            if archived:
                # Before anything runs: an archived agent step would fail the run mid-way, after the
                # earlier steps' side effects (eap_api.agent_archive).
                raise refuse(409, "; ".join(archived))
            problems = WorkflowService(self._db).reference_problems(spec, tenant_id)
            if problems:
                raise refuse(422, "; ".join(problems))

        run_id = run_id or uuid.uuid4()
        trace_id, traceparent = current_trace_context()
        try:
            _, created = run_store.create_workflow_run(
                tenant_id, workflow.id, version_row.version, input_json, run_id, trace_id=trace_id,
                traceparent=traceparent, rerun_of=rerun_of,
                options=RunOptions(pause_after_each_step=pause_after_each_step),
                trigger_id=trigger_id,
                # A run an outside system started acts as its trigger, for nobody (never the person who enabled it).
                actor=actor if trigger_id is None else RunActor(kind="webhook", subject=str(trigger_id)),
            )
        except RunIdConflict:
            raise refuse(409, "run_id is already in use") from None
        run = run_store.get_run(tenant_id, run_id)
        if run is None:  # pragma: no cover - deleted between insert and read
            raise refuse(404, "Run not found")
        if not created and (
            run["kind"] != "workflow"
            or run["workflow_id"] != str(workflow.id)
            or run["input"] != input_json
            or run["rerun_of"] != (None if rerun_of is None else str(rerun_of))
            # A child or scheduled run is never answered or started as a request's own; a trigger's only as its own.
            or run["parent_run_id"] is not None
            or run["schedule_id"] is not None
            or run["trigger_id"] != (None if trigger_id is None else str(trigger_id))
            or run["pause_after_each_step"] != pause_after_each_step
            or (version is not None and run["workflow_version"] != version)
        ):
            raise refuse(409, "run_id is already used by a different run request")
        if not created and run["workflow_version"] != version_row.version:
            # A retry without `version` after a newer publish: start exactly the recorded version.
            version_row = self._version_row(workflow, run["workflow_version"])
        # Recorded: commit, and hold no connection through the hand-off and the store calls after it.
        workflow_key, version_key = str(workflow.id), str(version_row.id)
        self._db.commit()
        run_store = self._runs
        owns_handoff = created or run_store.requeue_after_enqueue_failure(tenant_id, run_id)

        if owns_handoff or not finished_for_good(run):
            try:
                self._launcher.launch_workflow(
                    run_id=run_id,
                    tenant_id=tenant_id,
                    workflow_version_id=version_key,
                    input_json=run["input"],
                    traceparent=run.get("traceparent"),
                )
            except Exception as exc:
                log_failure(
                    log, "enqueue failed", exc, code="enqueue_failed", level=logging.ERROR,
                    run_id=str(run_id), tenant_id=tenant_id,
                )
                if owns_handoff:
                    try:
                        run_store.mark_enqueue_failed(tenant_id, run_id)
                    except Exception as mark_exc:  # noqa: BLE001 - the 503 below is the answer either way
                        log_failure(
                            log, "marking enqueue failure failed", mark_exc, code="enqueue_failed_mark",
                            level=logging.ERROR, run_id=str(run_id), tenant_id=tenant_id,
                        )
                raise refuse(
                    503, "Run recorded but could not be started; retry the same request (same run_id)"
                ) from None
        run = run_store.get_run(tenant_id, run_id) or run
        run_status, display_status = run["status"], run["display_status"]
        if run["error"] == ENQUEUE_FAILED_ERROR:
            run_status = display_status = "queued"
        log.info("workflow run %s queued: tenant=%s workflow=%s", run_id, tenant_id, workflow_key)
        return {
            "run_id": str(run["id"]),
            "kind": "workflow",
            "workflow_id": run["workflow_id"],
            "version": run["workflow_version"],
            "status": run_status,
            "display_status": display_status,
            "trace_id": run["trace_id"],
        }

    # ----------------------------------------------------------------------------- cancel

    def cancel(self, tenant_id: str, user_id: str, run_id: uuid.UUID) -> dict[str, Any]:
        """Cancel a run and its whole tree (`eap_api.services.run_cancel`); the 202 body."""
        canceller = RunCancelService(self._db, self._runs, self._events, self._launcher, self._access)
        return canceller.cancel(tenant_id, user_id, run_id)
