import React from "react";
import { type ClientScope } from "@/lib/oauthClients";
import { scopeText } from "@/lib/oauthConsent";

// What the register and edit dialogs of an OAuth client share.
export const fieldClass =
  "w-full min-w-0 rounded-md border border-input bg-surface px-3 py-1.5 text-label text-foreground outline-none placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50";
export const labelClass = "block text-label font-medium text-foreground";
export const hintClass = "text-caption text-muted-foreground";
export const alertClass = "rounded-md border border-destructive/30 bg-destructive/10 p-3 text-body text-destructive-text";

export const SCOPES: ClientScope[] = ["architect", "mcp", "manage"];

/** One checkbox per scope a client may ask for, each with what it lets the chat product do. */
export function ScopeCheckboxes({ selected, onChange }: { selected: string[]; onChange: (scopes: ClientScope[]) => void }) {
  const toggle = (scope: ClientScope, on: boolean) => onChange(SCOPES.filter((s) => (s === scope ? on : selected.includes(s))));
  return (
    <>
      {SCOPES.map((scope) => (
        <label key={scope} className="flex min-w-0 items-start gap-2 py-0.5 text-label text-foreground">
          <input type="checkbox" className="mt-1" checked={selected.includes(scope)} onChange={(e) => toggle(scope, e.target.checked)} />
          <span className="min-w-0"><span className="font-mono">{scope}</span><span className="block text-caption text-muted-foreground">{scopeText(scope)}</span></span>
        </label>
      ))}
    </>
  );
}
