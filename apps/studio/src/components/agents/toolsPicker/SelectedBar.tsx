"use client";

/** What the agent can use, at the top of the Tools step: a chip per selection (one per MCP server) and the risks. */
import React from "react";
import { X } from "lucide-react";
import { focusRing } from "./parts";

export interface SelectedChip {
  /** `<section>:<id>`. */
  key: string;
  label: string;
  /** What the remove button's name says after "Remove". */
  removes: string;
  onRemove: () => void;
}

const plural = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`;

export function SelectedBar({ chips, gated, outbound }: { chips: SelectedChip[]; gated: number; outbound: number }) {
  return (
    <section aria-labelledby="selected-tools-heading" data-testid="selected-bar" className="min-w-0 space-y-2 rounded-md border border-border bg-surface p-3">
      <div className="flex min-w-0 flex-wrap items-baseline justify-between gap-2">
        <h3 id="selected-tools-heading" className="text-label font-semibold text-foreground">
          Selected
        </h3>
        <p data-testid="selected-risks" aria-live="polite" className="text-caption text-muted-foreground">
          {plural(gated, "needs approval", "need approval")} · {plural(outbound, "sends data out", "send data out")}
        </p>
      </div>
      {chips.length === 0 ? (
        <p className="text-caption text-muted-foreground">Nothing selected yet.</p>
      ) : (
        <ul className="flex min-w-0 flex-wrap gap-2">
          {chips.map((chip) => (
            <li key={chip.key} data-testid="selected-chip" data-chip={chip.key} className="inline-flex min-w-0 max-w-full items-center gap-1 rounded-md border border-border py-0.5 pl-2 pr-1 text-caption text-foreground">
              <span className="min-w-0 truncate">{chip.label}</span>
              <button type="button" aria-label={`Remove ${chip.removes} from the selection`} onClick={chip.onRemove} className={`${focusRing} p-0.5 text-muted-foreground hover:text-foreground`}>
                <X aria-hidden="true" className="size-3" />
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
