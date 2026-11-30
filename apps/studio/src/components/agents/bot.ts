/**
 * `spec.bot` (eap_schemas.bot, docs/agents/supervision.md): what marks an agent as a Bot. The section's presence is the
 * mark, so an empty one is saved; blank fields are left out, as the API leaves them out. `template_id` has no field here
 * (the app that made the Bot sets it) and is kept.
 */
import type { AgentSpec, BotSection } from "@/lib/api";

export const MAX_ICON_GRAPHEMES = 8;
export const MAX_ICON_CHARS = 128;
export const MAX_BOT_SUMMARY_CHARS = 200;

export function botOf(spec: AgentSpec | null | undefined): BotSection | null {
  const value = spec?.bot;
  return value && typeof value === "object" ? value : null;
}

/** The section as saved. */
export function botValue(value: BotSection): BotSection {
  return Object.fromEntries(Object.entries(value).filter(([, v]) => v !== "" && v !== undefined && v !== null)) as BotSection;
}

export interface BotProblem {
  field: "icon" | "summary";
  message: string;
}

/** Characters as the API counts a summary: code points, not UTF-16 units. */
const codePoints = (text: string) => [...text].length;
const graphemes = (text: string) => [...new Intl.Segmenter(undefined, { granularity: "grapheme" }).segment(text)].length;

/** What the API would refuse in the section as typed (it trims both fields first). */
export function botProblems(spec: AgentSpec | null | undefined): BotProblem[] {
  const bot = botOf(spec);
  const problems: BotProblem[] = [];
  const icon = bot?.icon?.trim() ?? "";
  if (graphemes(icon) > MAX_ICON_GRAPHEMES || codePoints(icon) > MAX_ICON_CHARS) {
    problems.push({ field: "icon", message: `At most ${MAX_ICON_GRAPHEMES} characters, such as one emoji` });
  }
  if (codePoints(bot?.summary?.trim() ?? "") > MAX_BOT_SUMMARY_CHARS) {
    problems.push({ field: "summary", message: `At most ${MAX_BOT_SUMMARY_CHARS} characters` });
  }
  return problems;
}
