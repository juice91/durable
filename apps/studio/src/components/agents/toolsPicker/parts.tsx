"use client";

/** The shared pieces of the Tools step: section cards, tri-state boxes, risk badges and details. Tokens only. */
import React, { useId, useLayoutEffect, useRef, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { Badge } from "@/components/ui/Badge";
import { cn } from "@/lib/cn";
import { descriptionLines, selectAllPlan, triState, type PickerItem } from "./model";

export const focusRing = "rounded-sm focus:outline-none focus-visible:ring-2 focus-visible:ring-ring";
export const checkboxClass = "size-4 shrink-0 accent-primary focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed";

/** A select-all box: ticked, empty or mixed (`aria-checked="mixed"`, drawn indeterminate). */
export function TriStateCheckbox({
  items,
  room,
  label,
  id,
  onSelect,
}: {
  items: readonly PickerItem[];
  room?: number;
  label: string;
  id?: string;
  onSelect: (keys: string[], select: boolean) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  const state = triState(items);
  const plan = selectAllPlan(items, room);
  // After every render: a click clears `indeterminate` in the browser even when the state stays mixed.
  useLayoutEffect(() => {
    if (ref.current) ref.current.indeterminate = state === "mixed";
  });
  return (
    <input
      ref={ref}
      id={id}
      type="checkbox"
      className={checkboxClass}
      aria-label={label}
      aria-checked={state === "mixed" ? "mixed" : undefined}
      checked={state === "true"}
      disabled={plan.keys.length === 0}
      onChange={() => onSelect(plan.keys, plan.select)}
    />
  );
}

/** A disclosure button: a chevron and its label. */
export function DisclosureButton({
  open,
  controls,
  onClick,
  label,
  children,
  className,
}: {
  open: boolean;
  controls: string;
  onClick: () => void;
  label?: string;
  children?: React.ReactNode;
  className?: string;
}) {
  const Chevron = open ? ChevronDown : ChevronRight;
  return (
    <button type="button" aria-expanded={open} aria-controls={controls} aria-label={label} onClick={onClick} className={cn("inline-flex min-w-0 items-center gap-1", focusRing, className)}>
      <Chevron aria-hidden="true" className="size-icon shrink-0" />
      {children}
    </button>
  );
}

/**
 * One collapsible section: its title, "selected / total" and a select-all over the rows shown. A search opens a section
 * that matches and hides one that does not; a section with a problem stays open, so its field can take the focus.
 */
export function SectionCard({
  id,
  title,
  noun,
  items,
  shown,
  searching,
  forceOpen = false,
  room,
  selectAllId,
  onSelect,
  testId,
  rootRef,
  children,
}: {
  id: string;
  title: string;
  /** "built-in tools": what the select-all box names. */
  noun: string;
  items: readonly PickerItem[];
  /** The rows that match the search (all of them without one). */
  shown: readonly PickerItem[];
  searching: boolean;
  forceOpen?: boolean;
  /** How many more rows may be ticked, for a capped list. */
  room?: number;
  selectAllId?: string;
  onSelect: (keys: string[], select: boolean) => void;
  testId?: string;
  rootRef?: React.Ref<HTMLElement>;
  children: React.ReactNode;
}) {
  const [userOpen, setUserOpen] = useState(true);
  const open = searching || forceOpen || userOpen;
  const selected = items.filter((item) => item.checked).length;
  const bodyId = `${id}-body`;
  return (
    <section ref={rootRef} aria-labelledby={`${id}-heading`} data-testid={testId} className="min-w-0 rounded-md border border-border">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2">
        <TriStateCheckbox id={selectAllId} items={shown} room={room} label={searching ? `Select all matching ${noun}` : `Select all ${noun}`} onSelect={onSelect} />
        <h3 id={`${id}-heading`} className="min-w-0 flex-1 text-label font-semibold text-foreground">
          <DisclosureButton open={open} controls={bodyId} onClick={() => setUserOpen(!open)}>
            {title}
          </DisclosureButton>
        </h3>
        <span data-testid="section-count" className="text-caption text-muted-foreground">
          {selected} / {items.length} selected
        </span>
      </div>
      <div id={bodyId} hidden={!open}>
        <div className="min-w-0 space-y-3 border-t border-border p-3">{children}</div>
      </div>
    </section>
  );
}

/** What a row's tool is known to do. A badge appears only on evidence. */
export function RiskBadges({ approval, outbound, readOnly, waits, long }: { approval?: boolean; outbound?: boolean; readOnly?: boolean; waits?: boolean; long?: boolean }) {
  return (
    <>
      {approval ? <Badge variant="warning">needs approval</Badge> : null}
      {outbound ? <Badge variant="info">sends data out</Badge> : null}
      {readOnly ? <Badge variant="outline">read-only</Badge> : null}
      {waits ? <Badge variant="warning">may wait for a person</Badge> : null}
      {long ? <Badge variant="info">long-running</Badge> : null}
    </>
  );
}

/**
 * A "Details" disclosure for a model-facing description: the button, and the panel it opens. `compact` (the MCP grid)
 * shows the chevron alone.
 */
export function useDetails(name: string, description: string | null | undefined, { footer, compact = false }: { footer?: string; compact?: boolean } = {}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const button = description ? (
    <DisclosureButton open={open} controls={id} onClick={() => setOpen(!open)} label={`Details of ${name}`} className="text-caption text-muted-foreground hover:text-foreground">
      {compact ? null : <span aria-hidden="true">Details</span>}
    </DisclosureButton>
  ) : null;
  const panel = description ? (
    <div id={id} hidden={!open} className="min-w-0 basis-full">
      {open ? (
        <div className="min-w-0 space-y-1 rounded-md bg-muted p-2 text-caption text-foreground">
          {descriptionLines(description).map((line, index) => (
            <p key={index} className="break-words">
              {line.map((part, at) =>
                part.code ? (
                  <code key={at} className="break-all font-mono">
                    {part.text}
                  </code>
                ) : (
                  <React.Fragment key={at}>{part.text}</React.Fragment>
                ),
              )}
            </p>
          ))}
          {footer ? <div className="break-all font-mono text-muted-foreground">{footer}</div> : null}
        </div>
      ) : null}
    </div>
  ) : null;
  return { button, panel };
}

/** One row: checkbox and name, a one-line summary, badges; `children` (settings, details panel) go below. */
export function ToolRow({
  item,
  label,
  title,
  badges,
  actions,
  children,
  hidden,
  testId,
  toolId,
  checkboxId,
  note,
  onToggle,
}: {
  item: PickerItem;
  /** The checkbox's accessible name; it contains the visible title. */
  label: string;
  title: React.ReactNode;
  badges?: React.ReactNode;
  actions?: React.ReactNode;
  children?: React.ReactNode;
  hidden: boolean;
  testId?: string;
  toolId?: string;
  checkboxId?: string;
  note?: string | null;
  onToggle: () => void;
}) {
  const summaryId = useId();
  return (
    <li hidden={hidden} data-testid={testId} data-tool-id={toolId} className="min-w-0 border-t border-border first:border-t-0">
      <div className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 py-2">
        <label className={cn("inline-flex min-w-0 max-w-full items-center gap-2", item.disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer")}>
          <input
            id={checkboxId}
            type="checkbox"
            className={checkboxClass}
            aria-label={label}
            aria-describedby={item.summary ? summaryId : undefined}
            checked={item.checked}
            disabled={item.disabled}
            onChange={onToggle}
          />
          <span className="min-w-0 break-words text-label font-medium text-foreground">{title}</span>
        </label>
        <span id={summaryId} title={item.summary || undefined} className="min-w-0 flex-1 basis-48 truncate text-caption text-muted-foreground">
          {item.summary}
        </span>
        {note ? <span className="text-caption text-muted-foreground">{note}</span> : null}
        {badges}
        {actions}
      </div>
      {children}
    </li>
  );
}
