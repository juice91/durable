// The words for a waiting step's deadline: how long it waits, what happens then, and what did happen.
import type { StepDetail } from "./workflowRunState";
import type { OnTimeout } from "./workflows";

/** A value as text: a literal, a $ref's path or a $template's string. */
function valueText(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number") return `${value} s`;
  if (value && typeof value === "object") {
    const marker = value as { $ref?: unknown; $template?: unknown };
    if (typeof marker.$ref === "string") return marker.$ref;
    if (typeof marker.$template === "string") return marker.$template;
  }
  return JSON.stringify(value) ?? "";
}

export interface WaitFields {
  timeout_hours?: number | null;
  timeout?: unknown;
  deadline?: unknown;
  on_timeout?: OnTimeout;
  timeout_next?: string | null;
}

/** "timeout 4h", "timeout P7D · then escalate", "deadline input.at · then approves". */
export function waitSummary(step: WaitFields): string {
  const when =
    step.timeout_hours != null
      ? `timeout ${step.timeout_hours}h`
      : step.deadline != null
        ? `deadline ${valueText(step.deadline)}`
        : `timeout ${valueText(step.timeout)}`;
  const then =
    step.on_timeout === "continue"
      ? step.timeout_next
      : step.on_timeout === "approve"
        ? "approves"
        : step.on_timeout === "reject"
          ? "rejects"
          : step.on_timeout === "default"
            ? "submits the default"
            : null;
  return then ? `${when} · then ${then}` : when;
}

/** What happens if nobody decides in time. */
export function timeoutActionText(action: string | null | undefined, next?: string | null): string {
  switch (action) {
    case "continue":
      return next ? `The run continues at ${next}` : "The run continues";
    case "approve":
      return "Approved automatically";
    case "reject":
      return "Rejected automatically";
    case "default":
      return "The default data is submitted";
    default:
      return "The run fails";
  }
}

/** What did happen at a step's deadline, or null when a person decided (or nothing did yet). */
export function timeoutOutcomeText(detail: Pick<StepDetail, "decision">): string | null {
  const decision = detail.decision;
  if (!decision) return null;
  if (decision.timeoutAction === "run_deadline") return "The run reached its deadline while this step waited.";
  switch (decision.timeoutAction) {
    case "continue":
      return `Nobody decided in time: the run continued at ${decision.timeoutNext ?? "the timeout step"}.`;
    case "approve":
      return "Nobody decided in time: approved automatically.";
    case "reject":
      return "Nobody decided in time: rejected automatically.";
    case "default":
      return "Nobody decided in time: the default data was submitted.";
    case "fail":
      return "Nobody decided in time: the run failed.";
    default:
      return null;
  }
}

/** "in 7 d", "in 2 d 3 h", "in 2 h 5 min", "in 59 min", "in 30 s", or "passed" for a deadline; null when unknown. */
export function deadlineCountdown(iso: string | null | undefined, now: number): string | null {
  if (!iso) return null;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return null;
  const seconds = Math.round((at - now) / 1000);
  if (seconds <= 0) return "passed";
  if (seconds < 60) return `in ${seconds} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `in ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) {
    const rest = minutes % 60;
    return rest ? `in ${hours} h ${rest} min` : `in ${hours} h`;
  }
  const days = Math.floor(hours / 24);
  const rest = hours % 24;
  return rest ? `in ${days} d ${rest} h` : `in ${days} d`;
}
