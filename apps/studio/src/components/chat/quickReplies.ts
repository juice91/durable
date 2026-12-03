// Suggested replies: what an agent offers with `ui.suggest_replies` (the Architect, mainly), read from the turn's
// stored run events, so they survive a reload. The replies are plain strings, bounded here too: nothing in them is
// ever treated as markup.
import type { RunEvent } from "@/lib/runs";

/** The model-facing name of `ui.suggest_replies` in run events and message parts. */
export const SUGGEST_REPLIES_TOOL_NAME = "ui__suggest_replies";
export const MAX_SUGGESTED_REPLIES = 6;
export const MAX_SUGGESTED_REPLY_CHARS = 120;

export interface QuickReplyOffer {
  /** The run that offered them: using one retires the offer. */
  key: string;
  replies: readonly string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** The replies in a call's arguments (an object, or its JSON text): short non-empty strings, without repeats. */
function repliesOf(args: unknown): string[] {
  let value = args;
  if (typeof value === "string") {
    try {
      value = JSON.parse(value);
    } catch {
      return [];
    }
  }
  if (!isRecord(value) || !Array.isArray(value.replies)) return [];
  const replies = value.replies
    .filter((reply): reply is string => typeof reply === "string")
    .map((reply) => reply.trim())
    .filter((reply) => reply.length > 0 && reply.length <= MAX_SUGGESTED_REPLY_CHARS);
  return Array.from(new Set(replies)).slice(0, MAX_SUGGESTED_REPLIES);
}

/** The replies of a turn's last successful `ui.suggest_replies` call ([] when it made none). */
export function suggestedReplies(events: readonly RunEvent[]): string[] {
  const args = new Map<string, unknown>();
  let offered: string[] = [];
  const note = (call: unknown) => {
    if (isRecord(call) && call.tool_name === SUGGEST_REPLIES_TOOL_NAME && typeof call.tool_call_id === "string") {
      args.set(call.tool_call_id, call.args);
    }
  };
  for (const event of events) {
    if (event.type === "tool_call") note(event.data);
    else if (event.type === "model_message" && Array.isArray(event.data.tool_calls)) event.data.tool_calls.forEach(note);
    else if (event.type === "tool_result" && event.data.status === "ok" && typeof event.data.tool_call_id === "string") {
      if (args.has(event.data.tool_call_id)) offered = repliesOf(args.get(event.data.tool_call_id));
    }
  }
  return offered;
}
