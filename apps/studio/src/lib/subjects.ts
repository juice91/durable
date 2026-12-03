// Who is who: a recorded subject (`created_by`, `decided_by`, an audit actor) is either readable (an e-mail, a user
// name) or a stable id with its identity plug-in's prefix. People read e-mails, so the UI shows the e-mail where it knows
// it. The directory is filled from what the API already returns: the audit row's `actor_email`, the Members list (member
// id -> e-mail) and the caller's own capabilities. Those capabilities also say which prefixes mark unreadable ids and how
// to introduce one: an id nobody has introduced yet (an approval by someone who has since left, read by a non-admin)
// shows as a short, labelled id. Legacy e-mail rows and new id rows of the same person are not merged: both show the same
// e-mail.

const known = new Map<string, string>();
const unreadable = new Map<string, string>(); // subject prefix -> how to introduce an unknown one

export function rememberSubject(subject: string | null | undefined, email: string | null | undefined): void {
  if (subject && email && subject !== email) known.set(subject, email.toLowerCase());
}

/** What an identity plug-in declares about its subjects; without a label they are shown as they are. */
export function rememberSubjectStyle(prefix: string | null | undefined, label: string | null | undefined): void {
  if (prefix && label) unreadable.set(prefix, label);
}

/** Members come with the source's own user id; their principal subject is that id with the source's prefix. */
export function rememberMember(memberId: string, email: string | null | undefined, prefix: string | null | undefined): void {
  rememberSubject(`${prefix ?? ""}${memberId}`, email);
}

export function resetSubjectsForTests(): void {
  known.clear();
  unreadable.clear();
}

/** The text to show for a recorded subject. */
export function subjectLabel(subject: string | null | undefined): string {
  if (!subject) return "";
  const email = known.get(subject);
  if (email) return email;
  for (const [prefix, label] of unreadable) {
    if (subject.startsWith(prefix)) return `${label} ${subject.slice(prefix.length, prefix.length + 8)}…`;
  }
  return subject;
}
