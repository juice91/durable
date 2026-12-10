"use client";

import React, { useState } from "react";
import type { AgentSpec } from "@/lib/api";
import { AttachedScorers } from "@/components/agentPage/AttachedScorers";
import { SuggestedRules } from "@/components/evals/SuggestedRules";
import type { StepStatus } from "../specSections";
import type { EditorStepDefinition, StepProps } from "./types";

/**
 * Scorers: the reusable scorers attached to the saved agent. Unlike every other step this is not part
 * of the draft: an attach or detach is stored at once, never marks the form dirty, and Save draft and
 * Publish ignore it. It needs the saved agent, so a new agent is told to save first.
 */
export function ScorersStep({ services, spec }: StepProps) {
  const [reloadKey, setReloadKey] = useState(0); // bumped when a suggested rule was attached: reloads the list
  const { agentId, readOnly } = services;
  if (!agentId) return <p className="text-label text-muted-foreground" data-testid="scorers-save-first">Save the agent first to attach scorers.</p>;
  return (
    <>
      <p className="text-caption text-muted-foreground" data-testid="scorers-note">Changes here apply at once. They are not part of the draft or a publish.</p>
      <AttachedScorers key={reloadKey} agentId={agentId} mayEdit={!readOnly} />
      {readOnly ? null : (
        <SuggestedRules target={{ kind: "agent", id: agentId, name: spec.name }} heading="Suggested scorers" onChanged={() => setReloadKey((k) => k + 1)} />
      )}
    </>
  );
}

function scorersStatus(_spec: AgentSpec): StepStatus {
  return { text: "Applies at once", valid: true };
}

export const scorersStep: EditorStepDefinition = {
  id: "scorers",
  label: "Scorers",
  Component: ScorersStep,
  status: scorersStatus,
  // No spec key and no save error belongs here: the step is outside the draft.
  ownsError: () => false,
};
