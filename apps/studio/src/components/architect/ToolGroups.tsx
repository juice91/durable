"use client";

/**
 * The Architect form's long checkbox lists (tools, MCP tools): collapsible groups with a selected count, one line per
 * row with the model-facing description behind "Details", and a filter once the list is long.
 */
import React, { useId, useState } from "react";
import { Badge } from "@/components/ui/Badge";
import { firstSentence, matchesQuery } from "@/components/agents/toolsPicker/model";
import { DisclosureButton, ToolRow, useDetails } from "@/components/agents/toolsPicker/parts";
import type { ArchitectToolCategory, ArchitectToolOption } from "@/lib/architect";
import { byIntegration, INTEGRATIONS_TITLE } from "@/lib/toolIntegrations";

/** A list with more rows than this gets a filter box. */
export const FILTER_ABOVE = 8;

export interface CheckItem {
  key: string;
  title: string;
  /** The checkbox's accessible name, when the visible title is not enough on its own. */
  label?: string;
  summary: string;
  description?: string;
  checked: boolean;
  needsApproval?: boolean;
  unsafe?: boolean;
  /** The outside service the tool is for: listed under it as a sub-heading. */
  service?: string;
}

export interface CheckGroup {
  key: string;
  title: string;
  /** Open before anything is selected in it. */
  defaultOpen?: boolean;
  items: CheckItem[];
}

/** The groups in the order they are listed: the generic tools first, the unsafe ones last. */
const CATEGORIES: Record<ArchitectToolCategory, string> = {
  general: "General",
  content: "Web and content",
  knowledge: "Knowledge and data",
  integrations: INTEGRATIONS_TITLE,
  people: "People and approvals",
  workflow: "Workflow control",
  unsafe: "Unsafe",
};

/** The tools an agent may be given: the others only work as a workflow tool step. */
export const agentTools = (tools: readonly ArchitectToolOption[]) => tools.filter((tool) => tool.usable_in !== "workflow");

export function toolGroups(tools: readonly ArchitectToolOption[], selected: readonly string[]): CheckGroup[] {
  const categoryOf = (tool: ArchitectToolOption): ArchitectToolCategory => (tool.category && tool.category in CATEGORIES ? tool.category : "general");
  const item = (tool: ArchitectToolOption): CheckItem => ({
    key: tool.id,
    title: tool.title,
    summary: tool.summary || firstSentence(tool.description),
    description: tool.description,
    checked: selected.includes(tool.id),
    needsApproval: tool.requires_approval,
    unsafe: categoryOf(tool) === "unsafe",
    service: tool.integration || undefined,
  });
  // A tool that serves one outside service is listed in the Integrations group, whatever its category.
  const { general, services } = byIntegration(tools, (tool) => tool.integration);
  return (Object.keys(CATEGORIES) as ArchitectToolCategory[]).flatMap((category) => {
    const items = [
      ...general.filter((tool) => categoryOf(tool) === category),
      ...(category === "integrations" ? services.flatMap((service) => service.items) : []),
    ].map(item);
    return items.length > 0 ? [{ key: category, title: CATEGORIES[category], defaultOpen: category === "general", items }] : [];
  });
}

function Row({ item, hidden, onToggle }: { item: CheckItem; hidden: boolean; onToggle: (on: boolean) => void }) {
  const { button, panel } = useDetails(item.title, item.description, { footer: item.key });
  return (
    <ToolRow
      item={{ key: item.key, name: item.title, summary: item.summary, checked: item.checked, disabled: false }}
      label={item.label ?? item.title}
      title={item.title}
      hidden={hidden}
      toolId={item.key}
      onToggle={() => onToggle(!item.checked)}
      badges={
        <>
          {item.unsafe ? <Badge variant="warning">unsafe</Badge> : null}
          {item.needsApproval ? (
            <Badge variant="warning" data-testid="architect-needs-approval">needs approval</Badge>
          ) : null}
        </>
      }
      actions={button}
    >
      {panel}
    </ToolRow>
  );
}

function Rows({ items, searching, matches, onToggle, labelledBy }: { items: CheckItem[]; searching: boolean; matches: ReadonlySet<string>; onToggle: (key: string, on: boolean) => void; labelledBy?: string }) {
  return (
    <ul aria-label={labelledBy} className="min-w-0 border-t border-border px-3">
      {items.map((item) => (
        <Row key={item.key} item={item} hidden={searching && !matches.has(item.key)} onToggle={(on) => onToggle(item.key, on)} />
      ))}
    </ul>
  );
}

function Group({ group, query, matches, onToggle }: { group: CheckGroup; query: string; matches: ReadonlySet<string>; onToggle: (key: string, on: boolean) => void }) {
  const bodyId = useId();
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const selected = group.items.filter((item) => item.checked).length;
  // Sticky: a group that has held a selection (a draft filled it in, say) does not close when the last box is cleared.
  const [heldSelection, setHeldSelection] = useState(selected > 0);
  if (selected > 0 && !heldSelection) setHeldSelection(true);
  const searching = query !== "";
  const open = searching || (userOpen ?? (heldSelection || group.defaultOpen === true));
  const { general, services } = byIntegration(group.items, (item) => item.service);
  return (
    <div hidden={searching && matches.size === 0} data-testid="architect-tool-group" className="min-w-0 rounded-md border border-border">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 px-3 py-2">
        <h3 className="min-w-0 flex-1 text-label font-semibold text-foreground">
          <DisclosureButton open={open} controls={bodyId} onClick={() => setUserOpen(!open)} className="break-all">
            {group.title}
          </DisclosureButton>
        </h3>
        <span className="text-caption text-muted-foreground">
          {selected} of {group.items.length} selected
        </span>
      </div>
      <div id={bodyId} hidden={!open}>
        {general.length > 0 ? <Rows items={general} searching={searching} matches={matches} onToggle={onToggle} /> : null}
        {services.map(({ service, items }) => (
          <div key={service} hidden={searching && !items.some((item) => matches.has(item.key))}>
            <h4 className="border-t border-border px-3 pt-2 text-caption font-medium text-muted-foreground">{service}</h4>
            <Rows items={items} searching={searching} matches={matches} onToggle={onToggle} labelledBy={service} />
          </div>
        ))}
      </div>
    </div>
  );
}

export function ToolGroups({ groups, filterLabel, onToggle }: { groups: CheckGroup[]; filterLabel: string; onToggle: (key: string, on: boolean) => void }) {
  const [typed, setTyped] = useState("");
  const long = groups.reduce((count, group) => count + group.items.length, 0) > FILTER_ABOVE;
  const query = long ? typed.trim() : "";
  const found = groups.map(
    (group) => new Set(group.items.filter((item) => matchesQuery({ name: `${item.title} ${item.key} ${item.service ?? ""}`, summary: item.summary }, query)).map((item) => item.key)),
  );
  return (
    <div className="min-w-0 space-y-2">
      {long ? (
        <input
          type="search"
          aria-label={filterLabel}
          placeholder={filterLabel}
          value={typed}
          onChange={(event) => setTyped(event.target.value)}
          className="w-full min-w-0 rounded-md border border-input bg-surface px-3 py-2 text-body text-foreground focus:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        />
      ) : null}
      {query !== "" && found.every((matches) => matches.size === 0) ? (
        <p role="status" className="text-caption text-muted-foreground">No tools match “{query}”.</p>
      ) : null}
      {groups.map((group, index) => (
        <Group key={group.key} group={group} query={query} matches={found[index]} onToggle={onToggle} />
      ))}
    </div>
  );
}
