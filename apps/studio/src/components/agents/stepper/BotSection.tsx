"use client";

/**
 * The Identity step's Bot section (docs/agents/supervision.md): `spec.bot`, written through `onSpecChange` and removed
 * while the toggle is off. Tokens only.
 */
import React, { useRef } from "react";
import type { AgentSpec, BotSection as BotValue } from "@/lib/api";
import { botOf, botProblems, botValue, type BotProblem } from "../bot";
import { fieldClass, labelClass } from "./fieldStyles";
import { FieldProblem, groupClass, hintClass, legendClass } from "./knowledgeMemoryFields";

/** Element id of a Bot field (`bot-<field>`). */
export const botFieldId = (field: BotProblem["field"]) => `bot-${field}`;

export function BotSection({ spec, onSpecChange }: { spec: AgentSpec; onSpecChange: (patch: Record<string, unknown>) => void }) {
  const bot = botOf(spec);
  const problems = botProblems(spec);
  const problemFor = (field: BotProblem["field"]) => problems.find((p) => p.field === field)?.message ?? null;
  // What the section held when it was turned off, so turning it on again brings it back.
  const held = useRef<BotValue>({});
  const toggle = (on: boolean) => {
    if (!on) held.current = bot ?? {};
    onSpecChange({ bot: on ? held.current : undefined });
  };
  const set = (patch: BotValue) => onSpecChange({ bot: botValue({ ...bot, ...patch }) });
  const field = (name: BotProblem["field"], label: string, hint: string) => {
    const id = botFieldId(name);
    return (
      <div className="min-w-0">
        <label htmlFor={id} className={labelClass}>
          {label}
        </label>
        <input
          id={id}
          type="text"
          className={fieldClass}
          value={bot?.[name] ?? ""}
          aria-invalid={problemFor(name) ? true : undefined}
          aria-describedby={`${id}-hint ${id}-problem`}
          onChange={(e) => set({ [name]: e.target.value })}
        />
        <p id={`${id}-hint`} className={hintClass}>
          {hint}
        </p>
        <FieldProblem id={`${id}-problem`} message={problemFor(name)} />
      </div>
    );
  };

  return (
    <fieldset data-testid="bot-section" className={groupClass}>
      <legend className={legendClass}>
        <label className="inline-flex cursor-pointer items-center gap-1.5">
          <input type="checkbox" className="size-4 accent-primary" checked={bot !== null} onChange={(e) => toggle(e.target.checked)} />
          Bot
        </label>
      </legend>
      <p className={hintClass}>
        A Bot is listed among the Bots once published. To let it manage workflows and schedules, turn on Manage workflows on the Tools step.
      </p>
      {bot ? (
        <>
          {field("icon", "Icon (optional)", "Shown beside the name, such as one emoji.")}
          {field("summary", "Summary (optional)", "One or two sentences on what the Bot does.")}
        </>
      ) : null}
    </fieldset>
  );
}
