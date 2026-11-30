"use client";

/**
 * The Tools step's knowledge bases (`spec.knowledge_bases`): which ones the agent retrieves from. Top K, the minimum
 * score and the filter of each are set on the Knowledge step, which writes the same list.
 */
import React from "react";
import Link from "next/link";
import type { KnowledgeBase } from "@/lib/knowledge";
import { routes } from "@/lib/routes";
import { MAX_KNOWLEDGE_BASES_PER_AGENT, newKnowledgeBaseRef, type KnowledgeBaseRefSpec } from "../knowledgeMemory";
import { hintClass, problemClass } from "../stepper/knowledgeMemoryFields";
import { firstSentence, type PickerItem } from "./model";
import { RiskBadges, SectionCard, ToolRow, useDetails } from "./parts";
import type { LoadedList } from "./useListWhen";

export interface KnowledgeItem extends PickerItem {
  title: string;
  description: string | null;
}

/** Every knowledge base, then attached ids that name none. */
export function knowledgeItems(bases: readonly KnowledgeBase[] | null, refs: readonly KnowledgeBaseRefSpec[]): KnowledgeItem[] {
  const attached = new Set(refs.map((ref) => ref.id));
  const full = refs.length >= MAX_KNOWLEDGE_BASES_PER_AGENT;
  const known = new Set((bases ?? []).map((kb) => kb.id));
  const row = (id: string, title: string, description: string | null, count?: number | null): KnowledgeItem => ({
    key: id,
    title,
    name: title,
    description,
    summary: firstSentence(description) || (typeof count === "number" ? `${count} ${count === 1 ? "document" : "documents"}` : ""),
    checked: attached.has(id),
    disabled: !attached.has(id) && full,
  });
  return [
    ...(bases ?? []).map((kb) => row(kb.id, kb.name, kb.description, kb.document_count)),
    ...[...attached].filter((id) => !known.has(id)).map((id) => row(id, bases === null ? id : "Unknown knowledge base", null)),
  ];
}

function KnowledgeRow({ item, hidden, onToggle }: { item: KnowledgeItem; hidden: boolean; onToggle: () => void }) {
  const { button, panel } = useDetails(item.title, item.description, { footer: item.key });
  return (
    <ToolRow item={item} label={`Attach knowledge base ${item.title}`} title={item.title} hidden={hidden} onToggle={onToggle} badges={<RiskBadges readOnly />} actions={button}>
      {panel}
    </ToolRow>
  );
}

export function KnowledgeBasesSection({
  items,
  shown,
  searching,
  list,
  refs,
  onChange,
}: {
  items: KnowledgeItem[];
  shown: KnowledgeItem[];
  searching: boolean;
  list: LoadedList<KnowledgeBase>;
  refs: KnowledgeBaseRefSpec[];
  onChange: (next: KnowledgeBaseRefSpec[]) => void;
}) {
  const visible = new Set(shown.map((item) => item.key));
  const select = (ids: string[], on: boolean) => {
    const changed = new Set(ids);
    if (!on) return onChange(refs.filter((ref) => !changed.has(ref.id)));
    const attached = new Set(refs.map((ref) => ref.id));
    onChange([...refs, ...ids.filter((id) => !attached.has(id)).map(newKnowledgeBaseRef)]);
  };
  return (
    <SectionCard
      id="tool-knowledge"
      title="Knowledge bases"
      noun="knowledge bases"
      items={items}
      shown={shown}
      searching={searching}
      forceOpen={list.error !== null}
      room={MAX_KNOWLEDGE_BASES_PER_AGENT - refs.length}
      onSelect={select}
    >
      <p className="text-caption text-muted-foreground">
        Attached knowledge bases give the agent a <code className="font-mono">retrieve</code> tool. Set top K, a minimum score and filters on the Knowledge step.
      </p>
      {list.error ? (
        <p role="alert" className={problemClass}>
          Could not load knowledge bases: {list.error}
        </p>
      ) : list.items === null ? (
        <p role="status" className="text-caption text-muted-foreground">
          Loading knowledge bases…
        </p>
      ) : items.length === 0 ? (
        <p className="text-label text-muted-foreground">
          No knowledge bases yet.{" "}
          <Link href={routes.knowledge()} className="text-foreground underline underline-offset-2">
            Create one on the Knowledge page
          </Link>
          .
        </p>
      ) : null}
      <ul className="min-w-0">
        {items.map((item) => (
          <KnowledgeRow key={item.key} item={item} hidden={!visible.has(item.key)} onToggle={() => select([item.key], !item.checked)} />
        ))}
      </ul>
      {refs.length > 0 ? (
        <p className={hintClass}>
          {refs.length} attached (max {MAX_KNOWLEDGE_BASES_PER_AGENT})
        </p>
      ) : null}
    </SectionCard>
  );
}
