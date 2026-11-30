"use client";

/**
 * The Tools step's Supervision section (docs/agents/supervision.md): `spec.supervision`, written through
 * `onSpecChange` and left out while every setting is the default. Tokens only.
 */
import React, { useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import type { AgentSpec } from "@/lib/api";
import { Select } from "@/components/ui/Select";
import {
  DEFAULT_DIGEST,
  effectiveSupervision,
  MAX_PAUSE_AFTER,
  NOTIFY_EVENTS,
  NOTIFY_LABELS,
  supervisionOf,
  supervisionProblems,
  supervisionValue,
  WORKFLOW_MANAGEMENT_TOOL,
  type ChangeApproval,
  type SupervisionProblem,
  type SupervisionValue,
} from "../supervision";
import { fieldClass, labelClass } from "./fieldStyles";
import { FieldProblem, groupClass, hintClass, legendClass, NumberField } from "./knowledgeMemoryFields";

/** Element id of a supervision field (`supervision-<field>`). */
export const supervisionFieldId = (field: string) => `supervision-${field}`;

export function SupervisionSection({ spec, onSpecChange }: { spec: AgentSpec; onSpecChange: (patch: Record<string, unknown>) => void }) {
  const stored = supervisionOf(spec);
  const value = effectiveSupervision(stored);
  const problems = supervisionProblems(spec);
  const problemFor = (field: SupervisionProblem["field"]) => problems.find((p) => p.field === field)?.message ?? null;
  const set = (patch: SupervisionValue) => onSpecChange({ supervision: supervisionValue({ ...value, ...patch }) });
  const manages = (spec.tools ?? []).includes(WORKFLOW_MANAGEMENT_TOOL);
  const changeId = supervisionFieldId("change-approval");
  const failureId = supervisionFieldId("on-failure");
  // Collapsed for an agent that has neither the capability nor settings; open while it has either.
  const needed = manages || Object.keys(stored).length > 0;
  const [userOpen, setUserOpen] = useState(false);
  const open = needed || userOpen;
  const timeId = supervisionFieldId("digest-time");
  const zoneId = supervisionFieldId("digest-timezone");

  return (
    <fieldset data-testid="supervision-section" className={groupClass}>
      <legend className={legendClass}>
        <button
          type="button"
          aria-expanded={open}
          className="inline-flex items-center gap-1 rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => setUserOpen((value) => (needed ? true : !value))}
        >
          {open ? <ChevronDown aria-hidden="true" className="size-icon shrink-0" /> : <ChevronRight aria-hidden="true" className="size-icon shrink-0" />}
          Supervision
        </button>
      </legend>
      <p className={hintClass}>
        How this agent supervises the workflows and schedules it manages.
        {manages ? "" : " To let it manage them, turn on Manage workflows among the built-in tools."}
      </p>
      {open ? (
        <>

          <div className="min-w-0">
            <label id={`${changeId}-label`} htmlFor={changeId} className={labelClass}>
              Change approval
            </label>
            <Select
              id={changeId}
              aria-labelledby={`${changeId}-label`}
              aria-describedby={`${changeId}-hint`}
              value={value.change_approval}
              onValueChange={(next) => set({ change_approval: next as ChangeApproval })}
            >
              <option value="every_change">Every change</option>
              <option value="first_publish">First publish only</option>
            </Select>
            <p id={`${changeId}-hint`} className={hintClass}>
              {value.change_approval === "every_change"
                ? "Publishing or activating a workflow waits for a person every time."
                : "A person approves the first publish of a workflow the agent created; later edits apply without asking. A change that widens what runs can use always asks."}
            </p>
          </div>

          <fieldset className="min-w-0">
            <legend className={labelClass}>Notify on</legend>
            <div className="flex min-w-0 flex-wrap gap-x-4 gap-y-1">
              {NOTIFY_EVENTS.map((event) => (
                <label key={event} className="inline-flex cursor-pointer items-center gap-1.5 text-label text-foreground">
                  <input
                    type="checkbox"
                    className="size-4 accent-primary"
                    checked={value.notify_on.includes(event)}
                    onChange={(e) =>
                      set({ notify_on: e.target.checked ? [...value.notify_on, event] : value.notify_on.filter((v) => v !== event) })
                    }
                  />
                  {NOTIFY_LABELS[event]}
                </label>
              ))}
            </div>
            <p className={hintClass}>What a person is told about: a routine that needs attention, one that failed, an approval that waits.</p>
          </fieldset>

          <div className="min-w-0">
            <label className="inline-flex cursor-pointer items-center gap-1.5 text-label text-foreground">
              <input
                type="checkbox"
                className="size-4 accent-primary"
                checked={value.digest !== null}
                onChange={(e) => set({ digest: e.target.checked ? DEFAULT_DIGEST : null })}
              />
              Daily digest
            </label>
            <p className={hintClass}>One summary a day, at this time, instead of reading every run.</p>
            {value.digest ? (
              <div className="mt-2 grid min-w-0 grid-cols-1 gap-4 sm:grid-cols-2">
                <div className="min-w-0">
                  <label htmlFor={timeId} className={labelClass}>
                    Digest time (HH:MM)
                  </label>
                  <input
                    id={timeId}
                    type="text"
                    className={fieldClass}
                    value={value.digest.time}
                    aria-invalid={problemFor("digest-time") ? true : undefined}
                    aria-describedby={`${timeId}-problem`}
                    onChange={(e) => set({ digest: { ...value.digest!, time: e.target.value } })}
                  />
                  <FieldProblem id={`${timeId}-problem`} message={problemFor("digest-time")} />
                </div>
                <div className="min-w-0">
                  <label htmlFor={zoneId} className={labelClass}>
                    Digest time zone
                  </label>
                  <input
                    id={zoneId}
                    type="text"
                    className={fieldClass}
                    value={value.digest.timezone}
                    aria-invalid={problemFor("digest-timezone") ? true : undefined}
                    aria-describedby={`${zoneId}-problem`}
                    onChange={(e) => set({ digest: { ...value.digest!, timezone: e.target.value } })}
                  />
                  <FieldProblem id={`${zoneId}-problem`} message={problemFor("digest-timezone")} />
                </div>
              </div>
            ) : null}
          </div>

          <div className="min-w-0">
            <label id={`${failureId}-label`} htmlFor={failureId} className={labelClass}>
              On failure
            </label>
            <Select
              id={failureId}
              aria-labelledby={`${failureId}-label`}
              aria-describedby={`${failureId}-hint`}
              value={value.on_failure.mode}
              onValueChange={(mode) =>
                set({ on_failure: mode === "pause_after" ? { mode: "pause_after", failures: 3 } : { mode: "notify_only" } })
              }
            >
              <option value="notify_only">Notify only</option>
              <option value="pause_after">Pause after repeated failures</option>
            </Select>
            <p id={`${failureId}-hint`} className={hintClass}>
              What happens to a routine that keeps failing. Stored now; automatic pausing arrives with a later release.
            </p>
          </div>
          {value.on_failure.mode === "pause_after" ? (
            <NumberField
              id={supervisionFieldId("failures")}
              label={`Failures before pausing (1–${MAX_PAUSE_AFTER})`}
              value={value.on_failure.failures}
              min={1}
              max={MAX_PAUSE_AFTER}
              onChange={(failures) => set({ on_failure: { mode: "pause_after", failures } })}
              problem={problemFor("failures")}
            />
          ) : null}
        </>
      ) : null}
    </fieldset>
  );
}
