"use client";

// A chat turn that waits for a person says so: each undecided approval or input card on the page counts itself,
// and a line by the composer says how many wait and goes to the first one. Nothing is fetched for it.

import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/Button";

interface WaitingCards {
  cards: readonly HTMLElement[];
  /** Counts a card until the returned function is called. */
  add: (card: HTMLElement) => () => void;
}

const WaitingCardsContext = createContext<WaitingCards | null>(null);

export function WaitingCardsProvider({ children }: { children: React.ReactNode }) {
  const [cards, setCards] = useState<readonly HTMLElement[]>([]);
  const add = useCallback((card: HTMLElement) => {
    setCards((current) => [...current, card]);
    return () => setCards((current) => current.filter((item) => item !== card));
  }, []);
  const value = useMemo(() => ({ cards, add }), [cards, add]);
  return <WaitingCardsContext.Provider value={value}>{children}</WaitingCardsContext.Provider>;
}

/** Wraps a card; it counts while `waiting`. */
export function WaitingCard({ waiting = true, children, ...props }: React.HTMLAttributes<HTMLDivElement> & { waiting?: boolean }) {
  const add = useContext(WaitingCardsContext)?.add;
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!waiting || !add || !ref.current) return;
    return add(ref.current);
  }, [add, waiting]);
  return (
    <div {...props} ref={ref} tabIndex={-1}>
      {children}
    </div>
  );
}

const inPageOrder = (a: HTMLElement, b: HTMLElement) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);

export function WaitingBanner() {
  const cards = useContext(WaitingCardsContext)?.cards ?? [];
  const count = cards.length;
  const show = () => {
    const first = [...cards].sort(inPageOrder)[0];
    first?.scrollIntoView?.({ block: "start" });
    first?.focus({ preventScroll: true });
  };
  // The live region stays mounted, so that its first message is announced too.
  return (
    <div role="status">
      {count > 0 ? (
        <div data-testid="chat-waiting-banner" className="mb-2 flex min-w-0 flex-wrap items-center justify-between gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-label text-warning-text">
          <span className="min-w-0 break-words">
            Waiting for your decision on {count} {count === 1 ? "card" : "cards"}
          </span>
          <Button size="sm" variant="secondary" onClick={show}>
            Show
          </Button>
        </div>
      ) : null}
    </div>
  );
}
