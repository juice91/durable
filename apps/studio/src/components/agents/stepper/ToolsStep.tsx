"use client";

import React, { useRef, useState } from "react";
import { useParams } from "next/navigation";
import { api, type McpToolRef } from "@/lib/api";
import { listKnowledgeBases } from "@/lib/knowledge";
import { listTools } from "@/lib/tools";
import { listWorkflows } from "@/lib/workflows";
import { approvalProblems, approvalsOf, mcpApprovalRef, prunedApprovals } from "../agentCapabilities";
import { mcpGroupMatches, mcpGroups, McpToolPicker, useMcpServers } from "../McpToolPicker";
import { agentToolProblems, agentToolsOf, agentToolsValue } from "../agentTools";
import { knowledgeBasesOf, knowledgeBasesValue } from "../knowledgeMemory";
import { workflowToolProblems, workflowToolsOf, workflowToolsValue } from "../workflowTools";
import { agentItems, AgentToolsSection, agentToolFieldId } from "./AgentToolsStep";
import { workflowItems, WorkflowToolsSection, workflowToolFieldId } from "./WorkflowToolsStep";
import { stepForErrorMessage, stepStatus } from "../specSections";
import { APPROVAL_TIMEOUT_ID, ApprovalSettings, staleApprovalId, toggledApprovals } from "./ApprovalToggles";
import { ConnectionsField } from "./ConnectionsField";
import { SecretsField } from "./SecretsField";
import { SupervisionSection, supervisionFieldId } from "./SupervisionSection";
import { supervisionProblems } from "../supervision";
import { useShownOnce } from "./knowledgeMemoryFields";
import { fieldClass } from "./fieldStyles";
import { builtinItems, BuiltinToolsSection, IntegrationToolsSection } from "../toolsPicker/BuiltinToolsSection";
import { knowledgeItems, KnowledgeBasesSection } from "../toolsPicker/KnowledgeBasesSection";
import { ASKS_A_PERSON, matchesQuery, mcpRisk, type PickerItem } from "../toolsPicker/model";
import { SelectedBar, type SelectedChip } from "../toolsPicker/SelectedBar";
import { useListWhen } from "../toolsPicker/useListWhen";
import type { EditorStepDefinition, MissingField, StepProps } from "./types";

/**
 * Step 3: what the agent can call, in collapsible sections: built-in tools and, when there are any, integration tools
 * (both `spec.tools`), MCP tools
 * (`spec.mcp_tools`), the secrets it passes to them (`spec.secrets`), knowledge bases, agents as tools (`spec.agent_tools`) and workflows as tools
 * (`spec.workflow_tools`), under a search box and a summary of the selection. A selected tool's row carries its
 * "Require approval" toggle (AC.13: `spec.approvals`, edited through `onSpecChange`); the approval timeout follows
 * the lists. Unselecting a tool also drops its approval entry, so a save never names a tool the agent no longer has.
 */
export function ToolsStep({ draft, spec, onChange, onSpecChange }: StepProps) {
  const rootRef = useRef<HTMLDivElement>(null);
  // The agent being edited (`/agents/[id]/editor`): it cannot call itself, so it is not offered.
  const selfId = (useParams() as { id?: string } | null)?.id;
  const [query, setQuery] = useState("");
  const q = query.trim();
  const searching = q !== "";

  const knowledgeRefs = knowledgeBasesOf(spec);
  const agentRefs = agentToolsOf(spec);
  const workflowRefs = workflowToolsOf(spec);
  // The lists of agents, workflows and knowledge bases are loaded the first time the step is shown (or at once when the
  // spec lists some, so their names show).
  const shownOnce = useShownOnce(rootRef);
  const tools = useListWhen(true, listTools, "Failed to load tools");
  const bases = useListWhen(shownOnce || knowledgeRefs.length > 0, listKnowledgeBases, "Failed to load knowledge bases");
  const agents = useListWhen(shownOnce || agentRefs.length > 0, () => api.agents.list(), "Failed to load agents");
  const workflows = useListWhen(shownOnce || workflowRefs.length > 0, listWorkflows, "Failed to load workflows");
  const mcp = useMcpServers();

  const approvals = approvalsOf(spec);
  const setToolLists = (nextTools: string[], mcpTools: McpToolRef[]) => {
    onChange({ tools: nextTools, mcpTools });
    // Only when an entry goes, so an untouched agent's `approvals` (and its hash) is never rewritten.
    const pruned = prunedApprovals(approvals, nextTools, mcpTools);
    if (approvals && pruned?.tools.length !== approvals.tools.length) onSpecChange({ approvals: pruned });
  };
  const gated = new Set(approvals?.tools ?? []);
  const setApproval = (ref: string, on: boolean) => onSpecChange({ approvals: toggledApprovals(approvals, ref, on) });
  const selectBuiltin = (ids: string[], on: boolean) => {
    const changed = new Set(ids);
    const next = on ? [...draft.tools, ...ids.filter((id) => !draft.tools.includes(id))] : draft.tools.filter((id) => !changed.has(id));
    setToolLists(next, draft.mcpTools);
  };

  const platform = builtinItems(tools.items ?? (tools.error ? [] : null), draft.tools);
  const builtin = platform.filter((item) => !item.tool?.integration);
  const integration = platform.filter((item) => item.tool?.integration);
  // No empty section: none offered by the platform and none selected.
  const hasIntegrations = integration.some((item) => item.checked || !item.disabled);
  const groups = mcpGroups(draft.mcpTools, mcp);
  const knowledge = knowledgeItems(bases.items, knowledgeRefs);
  const agentRows = agentItems(agents.items, agentRefs, selfId);
  const workflowRows = workflowItems(workflows.items, workflowRefs);
  const matching = <T extends PickerItem>(items: T[]) => (searching ? items.filter((item) => matchesQuery(item, q)) : items);
  const shownBuiltin = matching(builtin);
  // A search for the service finds its tools.
  const shownIntegration = searching
    ? integration.filter((item) => matchesQuery({ name: `${item.name} ${item.tool?.integration}`, summary: item.summary }, q))
    : integration;
  const shownKnowledge = matching(knowledge);
  const shownAgents = matching(agentRows);
  const shownWorkflows = matching(workflowRows);
  const mcpMatches = !searching || groups.some((group) => mcpGroupMatches(group, q));
  const nothing = searching && !mcpMatches && [shownBuiltin, hasIntegrations ? shownIntegration : [], shownKnowledge, shownAgents, shownWorkflows].every((list) => list.length === 0);

  const toolById = new Map((tools.items ?? []).map((tool) => [tool.id, tool]));
  const mcpItemByKey = new Map(groups.flatMap((group) => group.items).map((item) => [item.key, item]));
  const nameIn = (rows: { key: string; title: string }[], id: string) => rows.find((row) => row.key === id)?.title ?? id;
  const chips: SelectedChip[] = [
    ...draft.tools.map((id) => {
      const label = toolById.get(id)?.title ?? id;
      return { key: `builtin:${id}`, label, removes: label, onRemove: () => selectBuiltin([id], false) };
    }),
    ...[...new Set(draft.mcpTools.map((ref) => ref.server))].map((server) => {
      const count = draft.mcpTools.filter((ref) => ref.server === server).length;
      return {
        key: `mcp:${server}`,
        label: `${server} · ${count} ${count === 1 ? "tool" : "tools"}`,
        removes: `all tools of ${server}`,
        onRemove: () => setToolLists(draft.tools, draft.mcpTools.filter((ref) => ref.server !== server)),
      };
    }),
    ...knowledgeRefs.map((ref) => ({
      key: `knowledge:${ref.id}`,
      label: nameIn(knowledge, ref.id),
      removes: `knowledge base ${nameIn(knowledge, ref.id)}`,
      onRemove: () => onSpecChange({ knowledge_bases: knowledgeBasesValue(knowledgeRefs.filter((other) => other.id !== ref.id)) }),
    })),
    ...agentRefs.map((ref) => ({
      key: `agent:${ref.agent_id}`,
      label: nameIn(agentRows, ref.agent_id),
      removes: `agent tool ${nameIn(agentRows, ref.agent_id)}`,
      onRemove: () => onSpecChange({ agent_tools: agentToolsValue(agentRefs.filter((other) => other.agent_id !== ref.agent_id)) }),
    })),
    ...workflowRefs.map((ref) => ({
      key: `workflow:${ref.workflow_id}`,
      label: nameIn(workflowRows, ref.workflow_id),
      removes: `workflow tool ${nameIn(workflowRows, ref.workflow_id)}`,
      onRemove: () => onSpecChange({ workflow_tools: workflowToolsValue(workflowRefs.filter((other) => other.workflow_id !== ref.workflow_id)) }),
    })),
  ];
  // A duplicated ref in a stored spec gets one chip.
  const uniqueChips = [...new Map(chips.map((chip) => [chip.key, chip])).values()];
  const selectedRefs = [...draft.tools, ...draft.mcpTools.map(mcpApprovalRef)];
  const gatedCount = selectedRefs.filter((ref) => gated.has(ref) || ASKS_A_PERSON.has(ref)).length;
  const outboundCount =
    draft.tools.filter((id) => toolById.get(id)?.side_effect).length +
    draft.mcpTools.filter((ref) => mcpRisk(mcpItemByKey.get(mcpApprovalRef(ref))?.annotations).outbound).length;

  return (
    <div ref={rootRef} className="min-w-0 space-y-4">
      <SelectedBar chips={uniqueChips} gated={gatedCount} outbound={outboundCount} />

      <div className="min-w-0">
        <label htmlFor="tool-search" className="sr-only">
          Search tools
        </label>
        <input
          id="tool-search"
          type="search"
          className={fieldClass}
          placeholder="Search tools, knowledge bases, agents and workflows by name or summary"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          // Enter in a search box must not submit the editor's form.
          onKeyDown={(event) => {
            if (event.key === "Enter") event.preventDefault();
          }}
        />
        <p aria-live="polite" data-testid={nothing ? "tool-search-empty" : undefined} className={nothing ? "mt-3 text-label text-muted-foreground" : "sr-only"}>
          {nothing ? `No tools match “${q}”.` : ""}
        </p>
      </div>

      <div hidden={searching && shownBuiltin.length === 0}>
        <BuiltinToolsSection
          items={builtin}
          shown={shownBuiltin}
          searching={searching}
          loading={tools.items === null && tools.error === null}
          error={tools.error}
          gated={gated}
          onSelect={selectBuiltin}
          onApproval={setApproval}
        />
      </div>

      {hasIntegrations ? (
        <div hidden={searching && shownIntegration.length === 0}>
          <IntegrationToolsSection items={integration} shown={shownIntegration} searching={searching} gated={gated} onSelect={selectBuiltin} onApproval={setApproval} />
        </div>
      ) : null}

      <McpToolPicker
        value={draft.mcpTools}
        onChange={(mcpTools) => setToolLists(draft.tools, mcpTools)}
        state={mcp}
        query={q}
        hidden={!mcpMatches}
        gated={gated}
        onApproval={setApproval}
      />

      <SecretsField value={spec.secrets ?? []} onChange={(secrets) => onSpecChange({ secrets: secrets.length > 0 ? secrets : undefined })} />

      <ConnectionsField value={spec.connections ?? []} onChange={(connections) => onSpecChange({ connections: connections.length > 0 ? connections : undefined })} />

      <div hidden={searching && shownKnowledge.length === 0}>
        <KnowledgeBasesSection
          items={knowledge}
          shown={shownKnowledge}
          searching={searching}
          list={bases}
          refs={knowledgeRefs}
          onChange={(next) => onSpecChange({ knowledge_bases: knowledgeBasesValue(next) })}
        />
      </div>

      <div hidden={searching && shownAgents.length === 0}>
        <AgentToolsSection spec={spec} onSpecChange={onSpecChange} list={agents} items={agentRows} shown={shownAgents} searching={searching} />
      </div>

      <div hidden={searching && shownWorkflows.length === 0}>
        <WorkflowToolsSection spec={spec} onSpecChange={onSpecChange} list={workflows} items={workflowRows} shown={shownWorkflows} searching={searching} />
      </div>

      <ApprovalSettings spec={spec} approvals={approvals} onChange={(next) => onSpecChange({ approvals: next })} />

      <SupervisionSection spec={spec} onSpecChange={onSpecChange} />
    </div>
  );
}

export const toolsStep: EditorStepDefinition = {
  id: "tools",
  label: "Tools",
  Component: ToolsStep,
  status: (spec) => stepStatus("tools", spec)!,
  ownsError: (message) => stepForErrorMessage(message) === "tools",
  missing: (_draft, spec): MissingField[] => [
    ...approvalProblems(spec).map((problem) => ({
      step: "tools",
      fieldId: problem.field === "timeout_hours" ? APPROVAL_TIMEOUT_ID : problem.field.startsWith("stale-") ? staleApprovalId(Number(problem.field.slice(6))) : "approvals-problem",
      message: problem.message,
    })),
    ...supervisionProblems(spec).map((problem) => ({ step: "tools", fieldId: supervisionFieldId(problem.field), message: problem.message })),
    // The "Agents as tools" section (spec.agent_tools) is part of this step.
    ...agentToolProblems(spec).map((problem) => ({ step: "tools", fieldId: agentToolFieldId(problem.field), message: problem.message })),
    // The "Workflows as tools" section (spec.workflow_tools) too.
    ...workflowToolProblems(spec).map((problem) => ({ step: "tools", fieldId: workflowToolFieldId(problem.field), message: problem.message })),
  ],
};
