"""The judge agent of live LLM-judge scorers (`eap-score-judge`).

Like `eap-judge` (eval runs) it is a generic agent constructed at import: fixed instructions
(eap_worker.evaluators.JUDGE_INSTRUCTIONS), the run's input and output only inside delimited,
escaped blocks of the user prompt, one tool-shaped verdict, no retry. Its model request is the DBOS
step `eap-score-judge__model.request`; the model and the answer's token limit are per call."""

from __future__ import annotations

from typing import Any

from pydantic_ai import Agent, ModelSettings, ToolOutput
from pydantic_ai.capabilities import ResolveModelId
from pydantic_ai.durable_exec.dbos import DBOSDurability
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters, ModelResolutionContext
from pydantic_ai.models.wrapper import WrapperModel

from eap_schemas.evals import JudgeVerdict
from eap_worker.crash import crash_point
from eap_worker.evaluators import JUDGE_INSTRUCTIONS
from eap_worker.models import PLACEHOLDER_MODEL, make_resolver
from eap_worker.observational import is_dbos_control_flow
from eap_worker.pricing import request_usage_input
from eap_worker.runtime import get_runtime

SCORE_JUDGE_NAME = "eap-score-judge"


class _ScoreJudgeModel(WrapperModel):
    """The resolved judge model, with the `score_judge_request` crash point right after the provider
    answered, inside the model-request step (before its checkpoint)."""

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        response = await super().request(messages, model_settings, model_request_parameters)
        crash_point("score_judge_request")
        return response


def _make_resolver():
    base = make_resolver(lambda: get_runtime().settings)

    def resolve(ctx: ModelResolutionContext[Any], model_id: str) -> Model | None:
        # `base` re-checks the allowlist (raises ModelNotAllowed) inside the model step: at call time.
        model = base(ctx, model_id)
        return _ScoreJudgeModel(model if model is not None else model_id)

    return resolve


score_judge: Agent[None, JudgeVerdict] = Agent(
    PLACEHOLDER_MODEL,  # placeholder; each call passes model=<the scorer's model id>
    name=SCORE_JUDGE_NAME,
    instructions=JUDGE_INSTRUCTIONS,
    output_type=ToolOutput(JudgeVerdict, name="final_result"),
    # One request per scorer and run: an answer that does not validate is a failure, never a second
    # (unbudgeted, unrecorded) request.
    retries=0,
    model_settings=ModelSettings(max_retries=0),
    capabilities=[
        ResolveModelId(_make_resolver()),
        DBOSDurability(
            model_step_config={"retries_allowed": True, "max_attempts": 2, "interval_seconds": 1.0, "backoff_rate": 2.0},
        ),
    ],
)


async def ask_score_judge(
    model_id: str, prompt: str, max_tokens: int
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """One judge call (workflow-side). Returns (verdict JSON or None, the request's usage input or
    None, the failure's type name or None). Never raises an Exception except DBOS control flow."""
    response: ModelResponse | None = None
    verdict: dict[str, Any] | None = None
    failure: str | None = None
    try:
        settings = ModelSettings(max_tokens=max_tokens)
        async with score_judge.iter(prompt, model=model_id, model_settings=settings) as run:
            async for node in run:
                if Agent.is_call_tools_node(node):
                    response = node.model_response
        if run.result is not None:
            verdict = run.result.output.model_dump(mode="json", by_alias=True)
        else:
            failure = "NoResult"
    except Exception as exc:  # noqa: BLE001 - a judge failure is a recorded score
        if is_dbos_control_flow(exc):
            raise
        verdict, failure = None, type(exc).__name__
    usage = request_usage_input(model_id, response.model_name, response.usage) if response is not None else None
    return verdict, usage, failure


__all__ = ["SCORE_JUDGE_NAME", "ask_score_judge", "score_judge"]
