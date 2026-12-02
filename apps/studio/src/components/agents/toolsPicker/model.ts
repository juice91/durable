/**
 * The pure parts of the Tools step: tri-state select-all, search, one-line summaries, how a long
 * model-facing description is broken up for its disclosure, and what is known about an agent or a
 * workflow offered as a tool. Nothing here writes the spec.
 */
import type { AgentSpec } from "@/lib/api";
import type { McpToolAnnotations } from "@/lib/mcpServers";
import type { WorkflowSpec, WorkflowStep } from "@/lib/workflows";
import { approvalsOf } from "../agentCapabilities";
import { WORKFLOW_MANAGEMENT_TOOL } from "../supervision";

export const MAX_SUMMARY_CHARS = 120;
/** Tools that ask a person whatever the approval settings say. */
export const ASKS_A_PERSON: ReadonlySet<string> = new Set(["secrets.request", WORKFLOW_MANAGEMENT_TOOL]);

/** One selectable row. */
export interface PickerItem {
  key: string;
  name: string;
  summary: string;
  checked: boolean;
  /** Its checkbox cannot be changed. */
  disabled: boolean;
}

type Selectable = Pick<PickerItem, "key" | "checked" | "disabled">;

export type TriState = "true" | "false" | "mixed";

/** The state of a select-all box. Rows that can never be ticked do not count. */
export function triState(items: readonly Selectable[]): TriState {
  const counted = items.filter((item) => item.checked || !item.disabled);
  const checked = counted.filter((item) => item.checked).length;
  if (checked === 0) return "false";
  return checked === counted.length ? "true" : "mixed";
}

/**
 * What a click on a select-all box does: tick every row that can still be ticked (at most `room` more), or, when there
 * is none, untick every row that can be changed.
 */
export function selectAllPlan(items: readonly Selectable[], room = Number.POSITIVE_INFINITY): { select: boolean; keys: string[] } {
  const add = items.filter((item) => !item.checked && !item.disabled).slice(0, Math.max(0, room));
  if (add.length > 0) return { select: true, keys: add.map((item) => item.key) };
  return { select: false, keys: items.filter((item) => item.checked && !item.disabled).map((item) => item.key) };
}

/** Every word of the query occurs in the name or the summary, ignoring case. */
export function matchesQuery(item: { name: string; summary: string }, query: string): boolean {
  const text = `${item.name} ${item.summary}`.toLowerCase();
  return query.toLowerCase().split(/\s+/).every((word) => text.includes(word));
}

const ABBREVIATION = /\b(?:e\.g|i\.e)\.$/i;

/** The first sentence of the first line, cut at 120 characters (as `eap_schemas.tools.tool_summary` does). */
export function firstSentence(text: string | null | undefined): string {
  const line = (text ?? "").split("\n").map((part) => part.trim()).find(Boolean) ?? "";
  let end = line.length;
  for (const match of line.matchAll(/[.!?](?=\s)|[\u3002\uff01\uff1f]/g)) {
    if (ABBREVIATION.test(line.slice(0, match.index + 1))) continue;
    end = match.index + 1;
    break;
  }
  const sentence = line.slice(0, end).replace(/\s+/g, " ");
  if (sentence.length <= MAX_SUMMARY_CHARS) return sentence;
  let cut = sentence.slice(0, MAX_SUMMARY_CHARS - 1);
  const space = cut.lastIndexOf(" ");
  if (sentence[cut.length] !== " " && space > MAX_SUMMARY_CHARS / 2) cut = cut.slice(0, space);
  return `${cut.trimEnd()}…`;
}

export interface DescriptionPart {
  text: string;
  code: boolean;
}

/** One line per sentence (or `;` clause) and per newline; never broken inside brackets or double quotes. */
function splitLine(line: string): string[] {
  const out: string[] = [];
  let depth = 0;
  let quoted = false;
  let start = 0;
  for (let i = 0; i < line.length; i += 1) {
    const char = line[i];
    if (char === '"') quoted = !quoted;
    else if (quoted) continue;
    else if ("{[(".includes(char)) depth += 1;
    else if ("}])".includes(char)) depth = Math.max(0, depth - 1);
    else if (depth === 0 && ".;!?".includes(char) && /\s/.test(line[i + 1] ?? "") && !ABBREVIATION.test(line.slice(0, i + 1))) {
      out.push(line.slice(start, i + 1));
      start = i + 1;
    }
  }
  out.push(line.slice(start));
  return out.map((part) => part.trim()).filter(Boolean);
}

/** Where the bracket opened at `from` closes, or -1. */
function closingBrace(line: string, from: number): number {
  let depth = 0;
  for (let i = from; i < line.length; i += 1) {
    if (line[i] === "{") depth += 1;
    else if (line[i] === "}" && (depth -= 1) === 0) return i;
  }
  return -1;
}

const IDENTIFIER = /secret:<[a-z_-]+>|\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+\b/g;

/** A line as plain text and code: `backticks`, {objects} and identifiers_like_this. */
function codeParts(line: string): DescriptionPart[] {
  const parts: DescriptionPart[] = [];
  const plain = (text: string) => {
    let last = 0;
    for (const match of text.matchAll(IDENTIFIER)) {
      if (match.index > last) parts.push({ text: text.slice(last, match.index), code: false });
      parts.push({ text: match[0], code: true });
      last = match.index + match[0].length;
    }
    if (last < text.length) parts.push({ text: text.slice(last), code: false });
  };
  let start = 0;
  for (let i = 0; i < line.length; i += 1) {
    const end = line[i] === "`" ? line.indexOf("`", i + 1) : line[i] === "{" ? closingBrace(line, i) : -1;
    if (end < 0) continue;
    plain(line.slice(start, i));
    parts.push({ text: line[i] === "`" ? line.slice(i + 1, end) : line.slice(i, end + 1), code: true });
    start = end + 1;
    i = end;
  }
  plain(line.slice(start));
  return parts;
}

/** A model-facing description as short lines, with its code marked. */
export function descriptionLines(description: string): DescriptionPart[][] {
  return description.split("\n").flatMap(splitLine).map(codeParts);
}

/**
 * What an MCP tool's hints say, for its badges. Only stated hints count; the protocol's defaults are not filled in, so
 * a tool that says nothing gets no badge. `readOnly`: the server says so and does not also say destructive.
 * `outbound`: it says the tool is not read-only, destructive, or reaches an open world (a read-only search does too:
 * the query leaves).
 */
export function mcpRisk(annotations: McpToolAnnotations | null | undefined): { outbound: boolean; readOnly: boolean } {
  const { readOnlyHint, destructiveHint, openWorldHint } = annotations ?? {};
  return {
    outbound: readOnlyHint === false || destructiveHint === true || openWorldHint === true,
    readOnly: readOnlyHint === true && destructiveHint !== true,
  };
}

function* everyStep(steps: readonly WorkflowStep[] | undefined): Generator<WorkflowStep> {
  for (const step of steps ?? []) {
    yield step;
    if (step.type === "foreach" || step.type === "loop") yield* everyStep(step.body?.steps);
  }
}

/** What a workflow's definition says: it waits for a person (approval, input), or sleeps (long-running). */
export function workflowTraits(spec: WorkflowSpec | null | undefined): { waits: boolean; long: boolean } {
  const types = new Set([...everyStep(spec?.steps)].map((step) => step.type));
  return { waits: types.has("approval") || types.has("input"), long: types.has("sleep") };
}

/** An agent whose definition gates a tool, or has a tool that asks a person. */
export function agentWaits(spec: AgentSpec | null | undefined): boolean {
  return (approvalsOf(spec)?.tools?.length ?? 0) > 0 || (spec?.tools ?? []).some((tool) => ASKS_A_PERSON.has(tool));
}
