"use client";

/**
 * The Tools step's platform tools (`spec.tools`): one row per catalogue tool, plus any selected id it no longer has.
 * Built-in tools and integration tools (one outside service each, listed under it) are two sections of the same kind.
 */
import React from "react";
import { CHANGES_VIA_APPROVAL, isReadOnlyTool } from "@/lib/toolEffects";
import { byIntegration, INTEGRATIONS_TITLE } from "@/lib/toolIntegrations";
import type { ToolDefinition } from "@/lib/tools";
import { builtinApprovalSuggestion } from "../agentCapabilities";
import { ApprovalToggle } from "../stepper/ApprovalToggles";
import { problemClass } from "../stepper/knowledgeMemoryFields";
import { ASKS_A_PERSON, firstSentence, type PickerItem } from "./model";
import { RiskBadges, SectionCard, ToolRow, useDetails } from "./parts";

export interface BuiltinItem extends PickerItem {
  /** Null for a selected id the catalogue does not list. */
  tool: ToolDefinition | null;
}

/** The rows, in catalogue order; selected ids it does not list come last (once the catalogue has loaded or failed). */
export function builtinItems(tools: readonly ToolDefinition[] | null, selected: readonly string[]): BuiltinItem[] {
  if (tools === null) return [];
  const known = new Set(tools.map((tool) => tool.id));
  // A tool only a workflow step can call is not offered to an agent; one the spec already lists stays, to be removed.
  const offered = tools.filter((tool) => !tool.workflow_step_only || selected.includes(tool.id));
  return [
    ...offered.map((tool) => ({
      key: tool.id,
      name: `${tool.title} (${tool.id})`,
      summary: tool.summary || firstSentence(tool.description),
      checked: selected.includes(tool.id),
      disabled: !tool.allowed,
      tool,
    })),
    ...selected
      .filter((id) => !known.has(id))
      .map((id) => ({ key: id, name: `${id} (${id})`, summary: "Not in the tool catalogue.", checked: true, disabled: false, tool: null })),
  ];
}

interface RowProps {
  item: BuiltinItem;
  hidden: boolean;
  gated: boolean;
  onToggle: () => void;
  onApproval: (on: boolean) => void;
  testId: string;
}

function BuiltinRow({ item, hidden, gated, onToggle, onApproval, testId }: RowProps) {
  const { tool, key: id } = item;
  const title = tool?.title ?? id;
  const { button, panel } = useDetails(title, tool?.description, { footer: id });
  return (
    <ToolRow
      item={item}
      label={item.name}
      title={title}
      hidden={hidden}
      testId={testId}
      toolId={id}
      onToggle={onToggle}
      note={tool && !tool.allowed ? "Disabled by platform policy" : null}
      badges={
        <RiskBadges
          approval={gated || ASKS_A_PERSON.has(id)}
          outbound={tool?.side_effect}
          // Workflow management and operation proposals change the platform, with a person's approval per change: not read-only.
          readOnly={tool ? isReadOnlyTool(tool) : false}
        />
      }
      actions={button}
    >
      {/* These tools ask a person per change (workflow management as the Supervision section says; every proposal is a card): no per-call toggle. */}
      {item.checked && !CHANGES_VIA_APPROVAL.has(id) ? (
        <div className="min-w-0 pb-2 pl-6">
          <ApprovalToggle toolRef={id} checked={gated} suggestion={builtinApprovalSuggestion(tool ?? undefined)} onChange={onApproval} />
        </div>
      ) : null}
      {panel}
    </ToolRow>
  );
}

interface SectionProps {
  items: BuiltinItem[];
  shown: BuiltinItem[];
  searching: boolean;
  gated: ReadonlySet<string>;
  onSelect: (ids: string[], select: boolean) => void;
  onApproval: (ref: string, on: boolean) => void;
}

function Rows({ items, shown, gated, onSelect, onApproval, testId, label }: Omit<SectionProps, "searching"> & { testId: string; label?: string }) {
  const visible = new Set(shown.map((item) => item.key));
  return (
    <ul aria-label={label} className="min-w-0">
      {items.map((item) => (
        <BuiltinRow
          key={item.key}
          item={item}
          hidden={!visible.has(item.key)}
          gated={gated.has(item.key)}
          testId={testId}
          onToggle={() => onSelect([item.key], !item.checked)}
          onApproval={(on) => onApproval(item.key, on)}
        />
      ))}
    </ul>
  );
}

export function BuiltinToolsSection({ loading, error, ...props }: SectionProps & { loading: boolean; error: string | null }) {
  const { items, shown, searching, onSelect } = props;
  return (
    <SectionCard id="builtin-tools" title="Built-in tools" noun="built-in tools" items={items} shown={shown} searching={searching} forceOpen={error !== null} onSelect={onSelect}>
      {error ? (
        <p role="alert" className={problemClass}>
          {error}
        </p>
      ) : null}
      {loading ? (
        <p role="status" className="text-caption text-muted-foreground">
          Loading tools…
        </p>
      ) : null}
      <Rows {...props} testId="builtin-tool-row" />
    </SectionCard>
  );
}

/** The integration tools, under their service's name. */
export function IntegrationToolsSection(props: SectionProps) {
  const { items, shown, searching, onSelect } = props;
  const visible = new Set(shown.map((item) => item.key));
  return (
    <SectionCard id="integration-tools" testId="integration-tools" title={INTEGRATIONS_TITLE} noun="integration tools" items={items} shown={shown} searching={searching} onSelect={onSelect}>
      {byIntegration(items, (item) => item.tool?.integration).services.map(({ service, items: list }) => (
        <div key={service} hidden={!list.some((item) => visible.has(item.key))}>
          <h4 className="text-caption font-medium text-muted-foreground">{service}</h4>
          <Rows {...props} items={list} label={service} testId="integration-tool-row" />
        </div>
      ))}
    </SectionCard>
  );
}
