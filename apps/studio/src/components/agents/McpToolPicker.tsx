"use client";

/**
 * The Tools step's MCP tools (`spec.mcp_tools`): one group per registered server. Tools are listed through the server's
 * connection test (on demand); when that fails the tool name can be typed instead. Publish checks the server.
 */
import React, { useEffect, useId, useState } from "react";
import type { McpToolRef } from "@/lib/api";
import { describeMcpError, mcpServers, mcpToolKey, type McpDiscoveredTool, type McpServer, type McpTestResult, type McpToolAnnotations } from "@/lib/mcpServers";
import { cn } from "@/lib/cn";
import { Button } from "@/components/ui/Button";
import { mcpApprovalSuggestion } from "./agentCapabilities";
import { ApprovalToggle } from "./stepper/ApprovalToggles";
import { fieldClass } from "./stepper/fieldStyles";
import { problemClass } from "./stepper/knowledgeMemoryFields";
import { firstSentence, matchesQuery, mcpRisk, type PickerItem } from "./toolsPicker/model";
import { checkboxClass, DisclosureButton, RiskBadges, SectionCard, TriStateCheckbox, useDetails } from "./toolsPicker/parts";

/** A server with more tools than this starts collapsed. */
export const MCP_GROUP_OPEN_MAX = 8;

export interface McpItem extends PickerItem {
  ref: McpToolRef;
  description: string | null;
  /** From this session's "Load tools" result, or null when not loaded or the tool has none. */
  annotations: McpToolAnnotations | null;
}

export interface McpGroup {
  name: string;
  /** Null: the spec names a server that is not registered (or the list has not loaded). */
  server: McpServer | null;
  warning: string | null;
  items: McpItem[];
}

export interface McpState {
  servers: McpServer[] | null;
  loadError: string | null;
  discovered: Record<string, McpTestResult>;
  loadingTools: Record<string, boolean>;
  loadTools: (server: McpServer) => void;
}

/** The registered servers, and the tools listed from them in this session. */
export function useMcpServers(): McpState {
  const [servers, setServers] = useState<McpServer[] | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [discovered, setDiscovered] = useState<Record<string, McpTestResult>>({});
  const [loadingTools, setLoadingTools] = useState<Record<string, boolean>>({});

  useEffect(() => {
    let cancelled = false;
    mcpServers.list()
      .then((list) => { if (!cancelled) setServers(list); })
      .catch((error: unknown) => { if (!cancelled) setLoadError(error instanceof Error ? error.message : "Failed to load MCP servers"); });
    return () => { cancelled = true; };
  }, []);

  const loadTools = async (server: McpServer) => {
    setLoadingTools((current) => ({ ...current, [server.id]: true }));
    try {
      const result = await mcpServers.test(server.id);
      setDiscovered((current) => ({ ...current, [server.id]: result }));
    } catch (error: unknown) {
      setDiscovered((current) => ({ ...current, [server.id]: { status: "error", error_code: error instanceof Error ? error.message : "connection_failed", tools: [] } }));
    } finally {
      setLoadingTools((current) => ({ ...current, [server.id]: false }));
    }
  };

  return { servers, loadError, discovered, loadingTools, loadTools: (server) => void loadTools(server) };
}

/** One group per enabled server and per server the agent already uses: its listed tools, then other selected ones. */
export function mcpGroups(value: readonly McpToolRef[], { servers, discovered }: Pick<McpState, "servers" | "discovered">): McpGroup[] {
  const byName = new Map((servers ?? []).map((server) => [server.name, server]));
  const names = [...new Set([...(servers ?? []).filter((server) => server.enabled).map((server) => server.name), ...value.map((ref) => ref.server)])];
  const selected = new Set(value.map(mcpToolKey));
  return names.map((name) => {
    const server = byName.get(name) ?? null;
    const listed: McpDiscoveredTool[] = server?.enabled ? (discovered[server.id]?.tools ?? []) : [];
    const known = new Set(listed.map((tool) => tool.name));
    const extra = value.filter((ref) => ref.server === name && !known.has(ref.tool)).map((ref) => ref.tool);
    const item = (tool: string, found?: McpDiscoveredTool): McpItem => {
      const ref = { server: name, tool };
      return {
        key: mcpToolKey(ref),
        name: mcpToolKey(ref),
        summary: found?.summary || firstSentence(found?.description),
        description: found?.description ?? null,
        annotations: found?.annotations ?? null,
        checked: selected.has(mcpToolKey(ref)),
        disabled: false,
        ref,
      };
    };
    const warning = servers === null ? null : !server ? "server not registered" : !server.enabled ? "server disabled" : null;
    return { name, server, warning, items: [...listed.map((tool) => item(tool.name, tool)), ...extra.map((tool) => item(tool))] };
  });
}

function McpCell({ item, hidden, gated, onToggle, onApproval }: { item: McpItem; hidden: boolean; gated: boolean; onToggle: () => void; onApproval: (on: boolean) => void }) {
  const summaryId = useId();
  const { button, panel } = useDetails(item.key, item.description, { compact: true });
  const risk = mcpRisk(item.annotations);
  return (
    <li
      hidden={hidden}
      data-testid={item.checked ? "mcp-selected-tool" : undefined}
      data-tool-ref={item.key}
      className={cn("group relative min-w-0 rounded-md border border-border bg-surface px-2 py-1.5", panel && "has-[button[aria-expanded=true]]:col-span-full")}
    >
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <label className="inline-flex min-w-0 flex-1 basis-32 cursor-pointer items-center gap-2">
          <input type="checkbox" className={checkboxClass} aria-label={item.key} aria-describedby={item.summary ? summaryId : undefined} checked={item.checked} onChange={onToggle} />
          <span className="min-w-0 break-all font-mono text-caption text-foreground">{item.ref.tool}</span>
        </label>
        {button}
        <RiskBadges approval={gated} outbound={risk.outbound} readOnly={risk.readOnly} />
        {item.checked ? (
          // A line of its own: beside the name it would squeeze it.
          <div className="min-w-0 basis-full pl-6">
            <ApprovalToggle toolRef={item.key} checked={gated} suggestion={mcpApprovalSuggestion(item.annotations)} onChange={onApproval} />
          </div>
        ) : null}
        {panel}
      </div>
      {item.summary ? (
        <span
          id={summaryId}
          className="pointer-events-none absolute left-0 top-full z-10 mt-1 hidden w-max max-w-xs rounded-md border border-border bg-surface-raised px-2 py-1 text-caption text-foreground shadow-raised group-focus-within:block group-hover:block"
        >
          {item.summary}
        </span>
      ) : null}
    </li>
  );
}

interface GroupProps {
  group: McpGroup;
  state: McpState;
  query: string;
  hidden: boolean;
  gated: ReadonlySet<string>;
  onSelect: (keys: string[], select: boolean) => void;
  onAdd: (ref: McpToolRef) => void;
  onApproval: (ref: string, on: boolean) => void;
}

function McpServerGroup({ group, state, query, hidden, gated, onSelect, onAdd, onApproval }: GroupProps) {
  const { name, server, items, warning } = group;
  const [userOpen, setUserOpen] = useState<boolean | null>(null);
  const [typed, setTyped] = useState("");
  const bodyId = useId();
  const searching = query !== "";
  const open = searching || (userOpen ?? items.length <= MCP_GROUP_OPEN_MAX);
  const shown = items.filter((item) => matchesQuery(item, query));
  const visible = new Set(shown.map((item) => item.key));
  const result = server ? state.discovered[server.id] : undefined;
  const loading = server ? state.loadingTools[server.id] : false;
  const addTyped = () => {
    const tool = typed.trim();
    if (!tool) return;
    onAdd({ server: name, tool });
    setTyped("");
  };
  return (
    <li hidden={hidden} data-testid="mcp-picker-server" data-server-name={name} className="min-w-0 space-y-2 rounded-md border border-border p-3">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1">
        <TriStateCheckbox items={shown} label={searching ? `Select all matching tools of ${name}` : `Select all tools of ${name}`} onSelect={onSelect} />
        <h4 className="min-w-0 text-label font-medium text-foreground">
          <DisclosureButton open={open} controls={bodyId} onClick={() => setUserOpen(!open)} className="break-all">
            {name}
          </DisclosureButton>
        </h4>
        <span className="text-caption text-muted-foreground">
          {items.filter((item) => item.checked).length} of {items.length} selected
        </span>
        {warning ? <span className="text-caption text-destructive-text">{warning}</span> : null}
        {server?.enabled ? (
          <div className="ml-auto flex min-w-0 flex-wrap items-center gap-2">
            <Button size="sm" disabled={loading} onClick={() => state.loadTools(server)}>
              {loading ? "Loading tools…" : result ? "Reload tools" : "Load tools"}
            </Button>
            <label htmlFor={`mcp-tool-name-${server.id}`} className="sr-only">
              Tool name on {name}
            </label>
            <input
              id={`mcp-tool-name-${server.id}`}
              placeholder="or type a tool name"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addTyped();
                }
              }}
              className={cn(fieldClass, "w-44")}
            />
            <Button size="sm" onClick={addTyped}>
              Add
            </Button>
          </div>
        ) : null}
      </div>
      {result?.status === "error" ? (
        <p className={problemClass}>Could not list tools: {describeMcpError(result.error_code)} You can still type a tool name.</p>
      ) : null}
      {result?.status === "ok" && result.tools.length === 0 ? <p className="text-caption text-muted-foreground">This server offers no tools.</p> : null}
      <div id={bodyId} hidden={!open}>
        <ul aria-label={`Tools of ${name}`} className="grid min-w-0 grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">
          {items.map((item) => (
            <McpCell
              key={item.key}
              item={item}
              hidden={!visible.has(item.key)}
              gated={gated.has(item.key)}
              onToggle={() => onSelect([item.key], !item.checked)}
              onApproval={(on) => onApproval(item.key, on)}
            />
          ))}
        </ul>
      </div>
    </li>
  );
}

/** A group is shown by a search when one of its tools matches, or, with none listed, its name does. */
export function mcpGroupMatches(group: McpGroup, query: string): boolean {
  if (query === "") return true;
  if (group.items.length === 0) return matchesQuery({ name: group.name, summary: "" }, query);
  return group.items.some((item) => matchesQuery(item, query));
}

export function McpToolPicker({
  value,
  onChange,
  state,
  query,
  hidden,
  gated,
  onApproval,
}: {
  value: McpToolRef[];
  onChange: (value: McpToolRef[]) => void;
  state: McpState;
  query: string;
  /** No server matches the search. */
  hidden: boolean;
  gated: ReadonlySet<string>;
  onApproval: (ref: string, on: boolean) => void;
}) {
  const groups = mcpGroups(value, state);
  const items = groups.flatMap((group) => group.items);
  const refs = new Map(items.map((item) => [item.key, item.ref]));
  const select = (keys: string[], on: boolean) => {
    const changed = new Set(keys);
    if (!on) return onChange(value.filter((ref) => !changed.has(mcpToolKey(ref))));
    const have = new Set(value.map(mcpToolKey));
    onChange([...value, ...keys.filter((key) => !have.has(key)).map((key) => refs.get(key)!)]);
  };
  const enabled = (state.servers ?? []).some((server) => server.enabled);
  return (
    <div hidden={hidden}>
      <SectionCard
        id="mcp-tools"
        title="MCP servers"
        noun="MCP tools"
        testId="mcp-tool-picker"
        items={items}
        shown={items.filter((item) => matchesQuery(item, query))}
        searching={query !== ""}
        forceOpen={state.loadError !== null}
        onSelect={select}
      >
        {state.loadError ? <p className="text-caption text-muted-foreground">MCP servers could not be loaded: {state.loadError}</p> : null}
        {state.servers !== null && !enabled ? <p className="text-caption text-muted-foreground">No enabled MCP servers. Register one on the MCP Servers page.</p> : null}
        <ul className="min-w-0 space-y-2">
          {groups.map((group) => (
            <McpServerGroup
              key={group.name}
              group={group}
              state={state}
              query={query}
              hidden={!mcpGroupMatches(group, query)}
              gated={gated}
              onSelect={select}
              onAdd={(ref) => {
                if (!value.some((item) => mcpToolKey(item) === mcpToolKey(ref))) onChange([...value, ref]);
              }}
              onApproval={onApproval}
            />
          ))}
        </ul>
      </SectionCard>
    </div>
  );
}
