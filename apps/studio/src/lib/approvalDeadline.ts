// When a waiting approval ends, in the reader's local time, and what happens then.

export type DeadlineKind = "tool" | "question" | "step" | "input";

const startOfDay = (date: Date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();

/** "10:31 today", "10:31 tomorrow" or "10:31 on Dec 9" in local time; null without a readable deadline. */
export function deadlineMoment(iso: string | null | undefined, now: number): string | null {
  if (!iso) return null;
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return null;
  const time = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" }).format(at);
  const today = new Date(now);
  // Rounded: a day around a clock change is 23 or 25 hours long.
  const days = Math.round((startOfDay(at) - startOfDay(today)) / 86_400_000);
  if (days === 0) return `${time} today`;
  if (days === 1) return `${time} tomorrow`;
  const year = at.getFullYear() === today.getFullYear() ? undefined : "numeric";
  return `${time} on ${new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year }).format(at)}`;
}

const OUTCOME: Record<DeadlineKind, { ifNobody: string; then: string }> = {
  tool: { ifNobody: "decides", then: "it is denied" },
  question: { ifNobody: "answers", then: "it is declined" },
  step: { ifNobody: "decides", then: "the run fails" },
  input: { ifNobody: "answers", then: "the run fails" },
};

/** "If nobody decides by 10:31 tomorrow, it is denied." */
export function deadlineSentence(kind: DeadlineKind, iso: string | null | undefined, now: number): string | null {
  const moment = deadlineMoment(iso, now);
  if (!iso || !moment) return null;
  const { ifNobody, then } = OUTCOME[kind];
  return Date.parse(iso) <= now ? `The deadline (${moment}) has passed: ${then}.` : `If nobody ${ifNobody} by ${moment}, ${then}.`;
}
