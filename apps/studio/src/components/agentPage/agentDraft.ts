import type { Agent, AgentVersion } from "@/lib/api";
import { canonicalJson } from "@/components/agents/specSections";

/** The saved draft differs from the latest published version (the versions list's Draft row). */
export function draftDiffersFromLatest(agent: Agent, versions: AgentVersion[]): boolean {
  const latest = versions.reduce<AgentVersion | null>((best, v) => (best === null || v.version > best.version ? v : best), null);
  if (!latest?.spec) return false;
  return canonicalJson(agent.draft_spec) !== canonicalJson(latest.spec);
}
