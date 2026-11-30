// The `sleep` step's words: how long it waits, or until when.
import type { SleepStep } from "./workflows";

/** A `duration` or `until` value as text: a literal, a $ref's path or a $template's string. */
function valueText(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number") return String(value);
  if (value && typeof value === "object") {
    const marker = value as { $ref?: unknown; $template?: unknown };
    if (typeof marker.$ref === "string") return marker.$ref;
    if (typeof marker.$template === "string") return marker.$template;
  }
  return JSON.stringify(value) ?? "";
}

/** "for P3D", "for 90 s", "until 2026-12-01T09:00:00+08:00", "until input.at". */
export function sleepSummary(step: Pick<SleepStep, "duration" | "until">): string {
  if (step.until !== undefined && step.until !== null) return `until ${valueText(step.until)}`;
  return typeof step.duration === "number" ? `for ${step.duration} s` : `for ${valueText(step.duration)}`;
}
