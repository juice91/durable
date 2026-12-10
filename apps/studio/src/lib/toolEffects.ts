/** What a built-in tool does to the platform, beyond its declared `side_effect` (shown by the Tools page and the agent tool picker). */

/** The capability's tool id: an agent that lists it can manage workflows and schedules. */
export const WORKFLOW_MANAGEMENT_TOOL = "workflows.manage";
/** The tool that proposes a change to the platform as a card; the call itself writes only the proposal. */
export const OPERATIONS_PROPOSE_TOOL = "operations.propose";

/**
 * Tools that change the platform only through a person's approval. Their declaration says `side_effect: false`
 * (the call itself writes no platform state, and the worker's side-effect recording follows that), but they are not
 * read-only: an approved change takes effect. Studio shows them as asking a person, never as read-only.
 */
export const CHANGES_VIA_APPROVAL: ReadonlySet<string> = new Set([WORKFLOW_MANAGEMENT_TOOL, OPERATIONS_PROPOSE_TOOL]);

/** A tool that is read-only for people: no side effect, and it does not change the platform through an approval. */
export function isReadOnlyTool(tool: { id: string; side_effect: boolean }): boolean {
  return !tool.side_effect && !CHANGES_VIA_APPROVAL.has(tool.id);
}
