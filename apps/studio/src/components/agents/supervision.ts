/**
 * `spec.supervision` (eap_schemas.supervision, docs/agents/supervision.md): when a person is asked before the agent
 * changes workflows and schedules, and what is notified. The section is left out of the spec while every setting is the
 * default, as the API leaves it out, so an untouched agent keeps its exact JSON and hash. Only `change_approval` is
 * enforced today; the others are stored for the supervision features that follow.
 */
import type { AgentSpec } from "@/lib/api";

/** The capability's tool id: an agent that lists it can manage workflows and schedules. */
export const WORKFLOW_MANAGEMENT_TOOL = "workflows.manage";

export const NOTIFY_EVENTS = ["attention", "failure", "approval_needed"] as const;
export type NotifyEvent = (typeof NOTIFY_EVENTS)[number];
export const NOTIFY_LABELS: Record<NotifyEvent, string> = { attention: "Attention", failure: "Failure", approval_needed: "Approval needed" };
export const MAX_PAUSE_AFTER = 20;
export const DEFAULT_DIGEST = { time: "09:00", timezone: "UTC" };

export type ChangeApproval = "every_change" | "first_publish";
export interface SupervisionValue {
  change_approval?: ChangeApproval;
  notify_on?: NotifyEvent[];
  digest?: { time: string; timezone: string } | null;
  on_failure?: { mode: "notify_only" | "pause_after"; failures?: unknown };
}

export function supervisionOf(spec: AgentSpec | null | undefined): SupervisionValue {
  const value = (spec as { supervision?: SupervisionValue | null } | null | undefined)?.supervision;
  return value && typeof value === "object" ? value : {};
}

/** The settings with every default filled in. */
export function effectiveSupervision(value: SupervisionValue) {
  return {
    change_approval: value.change_approval ?? ("every_change" as ChangeApproval),
    notify_on: value.notify_on ?? [...NOTIFY_EVENTS],
    digest: value.digest ?? null,
    on_failure: value.on_failure ?? { mode: "notify_only" as const },
  };
}

/** `supervision` as saved: undefined (no key) when everything is the default. */
export function supervisionValue(value: SupervisionValue): SupervisionValue | undefined {
  const { change_approval, notify_on, digest, on_failure } = effectiveSupervision(value);
  const events = NOTIFY_EVENTS.filter((event) => notify_on.includes(event));
  const failure =
    on_failure.mode === "pause_after" ? { mode: on_failure.mode, failures: on_failure.failures } : { mode: "notify_only" as const };
  if (change_approval === "every_change" && events.length === NOTIFY_EVENTS.length && !digest && failure.mode === "notify_only") return undefined;
  return { change_approval, notify_on: events, ...(digest ? { digest } : {}), on_failure: failure };
}

export interface SupervisionProblem {
  field: "digest-time" | "digest-timezone" | "failures";
  message: string;
}

function knownTimeZone(timeZone: string): boolean {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone });
    return true;
  } catch {
    return false;
  }
}

/** What the API would refuse in the settings as typed. */
export function supervisionProblems(spec: AgentSpec | null | undefined): SupervisionProblem[] {
  const { digest, on_failure } = effectiveSupervision(supervisionOf(spec));
  const problems: SupervisionProblem[] = [];
  if (digest) {
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(digest.time)) problems.push({ field: "digest-time", message: "Use HH:MM, from 00:00 to 23:59" });
    if (!digest.timezone || !knownTimeZone(digest.timezone)) {
      problems.push({ field: "digest-timezone", message: "Use an IANA time zone such as UTC or Asia/Taipei" });
    }
  }
  if (on_failure.mode === "pause_after") {
    const n = on_failure.failures;
    if (typeof n !== "number" || !Number.isInteger(n) || n < 1 || n > MAX_PAUSE_AFTER) {
      problems.push({ field: "failures", message: `A whole number from 1 to ${MAX_PAUSE_AFTER}` });
    }
  }
  return problems;
}

/** The settings in words, for the agent's configuration panel. */
export function supervisionSummary(value: SupervisionValue | undefined): string[] {
  const { change_approval, notify_on, digest, on_failure } = effectiveSupervision(value ?? {});
  return [
    change_approval === "first_publish" ? "Asks before the first publish and any widening change" : "Asks before every change",
    notify_on.length > 0 ? `Notifies on ${notify_on.map((e) => NOTIFY_LABELS[e].toLowerCase()).join(", ")}` : "Notifies on nothing",
    digest ? `Digest daily at ${digest.time} (${digest.timezone})` : "No digest",
    on_failure.mode === "pause_after" ? `On failure: pause after ${String(on_failure.failures)} failures` : "On failure: notify only",
  ];
}
