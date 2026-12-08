// Why a call that waits for approval could not succeed: the `refusal` field of its waiting event, else the words
// an Architect card's summary has ("It would be refused …"), which is all that cards raised without the field carry.

export interface ApprovalRefusal {
  code: string;
  message: string;
  /** What to change; empty when the message already says it. */
  fix: string;
}

const IN_SUMMARY = /It would be refused(?: now)?:\s*([\s\S]+)$/;

export function parseRefusal(value: unknown): ApprovalRefusal | null {
  if (typeof value !== "object" || value === null) return null;
  const { code, message, fix } = value as Record<string, unknown>;
  if (typeof message !== "string" || !message.trim()) return null;
  return { code: typeof code === "string" ? code : "", message, fix: typeof fix === "string" ? fix : "" };
}

export function approvalRefusal(toolName: string, summary: string | null | undefined, refusal?: ApprovalRefusal | null): ApprovalRefusal | null {
  if (refusal) return refusal;
  if (!toolName.startsWith("architect")) return null;
  const message = summary?.match(IN_SUMMARY)?.[1].trim();
  return message ? { code: "", message, fix: "" } : null;
}

const sentence = (text: string) => {
  const trimmed = text.trim();
  return !trimmed || /[.!?]$/.test(trimmed) ? trimmed : `${trimmed}.`;
};

/** The reason and the fix as sentences. */
export function refusalText(refusal: ApprovalRefusal): string {
  return [sentence(refusal.message), sentence(refusal.fix)].filter(Boolean).join(" ");
}

const CLOSING = " Fix that, then ask again.";

/** The denial comment that tells the agent what to change, at most `limit` characters. */
export function refusalComment(refusal: ApprovalRefusal, limit: number): string {
  const body = `Denied because this call would be refused: ${refusalText(refusal)}`;
  const room = limit - CLOSING.length;
  return `${body.length > room ? `${body.slice(0, room - 1)}…` : body}${CLOSING}`;
}
