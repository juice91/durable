// What the account menu and the Profile page say about the signed-in person. Names and labels only, never a token.
import { authConfig } from "./auth/controller";
import type { IamMe } from "./iam";

export interface AccountLink {
  id: "manage" | "password" | "two-factor";
  label: string;
  href: string;
}

/** The identity provider's self-service page for the signed-in person, as its plug-in declares it. Only where Studio
 *  itself signed them in through that provider, and only a web address. */
function accountPageUrl(me: IamMe): string | null {
  const url = me.sign_in?.account_url;
  return authConfig() && url && /^https?:\/\//.test(url) ? url : null;
}

/** Empty for a sign-in with no account page (the SSH loopback page, Cloudflare Access, the built-in admin, API keys). */
export function accountLinks(me: IamMe): AccountLink[] {
  const href = accountPageUrl(me);
  if (!href) return [];
  return [
    { id: "manage", label: "Manage account", href },
    { id: "password", label: "Change password", href },
    { id: "two-factor", label: "Two-factor", href },
  ];
}

export function signInMethod(me: IamMe): string {
  return me.sign_in?.label || me.provider || "Unknown";
}

export const ROLE_MEANING: Record<string, string> = {
  admin: "Manages the tenant: members, secrets, API keys and the audit log, plus everything an editor does.",
  editor: "Builds and runs agents, workflows and knowledge bases.",
  viewer: "Read-only: looks at agents, runs and results but changes nothing.",
};

export function roleMeaning(role: string): string {
  return ROLE_MEANING[role] ?? "A role defined outside Studio.";
}

/** "14:32" today, otherwise the local date and time. */
export function formatUntil(expiresAt: number, now: number = Date.now()): string {
  const at = new Date(expiresAt);
  const sameDay = at.toDateString() === new Date(now).toDateString();
  return sameDay ? at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : at.toLocaleString();
}
