"use client";

/** The Tools step's built-in tools (`spec.tools`): one row per catalogue tool, plus any selected id it no longer has. */
import React from "react";
import { CHANGES_VIA_APPROVAL, isReadOnlyTool } from "@/lib/toolEffects";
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
  return [
    ...tools.map((tool) => ({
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
}

function BuiltinRow({ item, hidden, gated, onToggle, onApproval }: RowProps) {
  const { tool, key: id } = item;
  const title = tool?.title ?? id;
  const { button, panel } = useDetails(title, tool?.description, { footer: id });
  return (
    <ToolRow
      item={item}
      label={item.name}
      title={title}
      hidden={hidden}
      testId="builtin-tool-row"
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

export function BuiltinToolsSection({
  items,
  shown,
  searching,
  loading,
  error,
  gated,
  onSelect,
  onApproval,
}: {
  items: BuiltinItem[];
  shown: BuiltinItem[];
  searching: boolean;
  loading: boolean;
  error: string | null;
  gated: ReadonlySet<string>;
  onSelect: (ids: string[], select: boolean) => void;
  onApproval: (ref: string, on: boolean) => void;
}) {
  const visible = new Set(shown.map((item) => item.key));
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
      <ul className="min-w-0">
        {items.map((item) => (
          <BuiltinRow
            key={item.key}
            item={item}
            hidden={!visible.has(item.key)}
            gated={gated.has(item.key)}
            onToggle={() => onSelect([item.key], !item.checked)}
            onApproval={(on) => onApproval(item.key, on)}
          />
        ))}
      </ul>
    </SectionCard>
  );
}
