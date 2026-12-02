"use client";

import React from "react";
import { Button } from "@/components/ui/Button";

/** The Secrets list's filters: tag buttons (all pressed tags must be on a secret) and "Unused only". */
export function SecretFilters({ tags, selected, onSelected, unusedOnly, onUnusedOnly }: { tags: string[]; selected: string[]; onSelected: (tags: string[]) => void; unusedOnly: boolean; onUnusedOnly: (unusedOnly: boolean) => void }) {
  return (
    <div role="group" aria-label="Filter secrets" className="flex min-w-0 flex-wrap items-center gap-2">
      {tags.map((tag) => {
        const pressed = selected.includes(tag);
        return (
          <Button key={tag} type="button" size="sm" variant={pressed ? "primary" : "secondary"} aria-pressed={pressed} onClick={() => onSelected(pressed ? selected.filter((other) => other !== tag) : [...selected, tag])}>
            {tag}
          </Button>
        );
      })}
      <label className="flex items-center gap-1.5 text-label text-foreground">
        <input type="checkbox" checked={unusedOnly} onChange={(event) => onUnusedOnly(event.target.checked)} />
        Unused only
      </label>
      <p className="w-full text-caption text-muted-foreground">Unused: nothing stored refers to it. A name computed while a run executes cannot be seen.</p>
    </div>
  );
}
