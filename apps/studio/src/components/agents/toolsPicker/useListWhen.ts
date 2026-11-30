"use client";

import { useEffect, useRef, useState } from "react";

export interface LoadedList<T> {
  items: T[] | null;
  error: string | null;
}

/** Loads a list once, as soon as `wanted` is true. */
export function useListWhen<T>(wanted: boolean, load: () => Promise<T[]>, failure: string): LoadedList<T> {
  const [items, setItems] = useState<T[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const loader = useRef(load);

  useEffect(() => {
    if (!wanted) return;
    let cancelled = false;
    Promise.resolve()
      .then(() => loader.current())
      .then((loaded) => {
        if (!cancelled) setItems(loaded ?? []);
      })
      .catch((cause: unknown) => {
        if (!cancelled) setError(cause instanceof Error ? cause.message : failure);
      });
    return () => {
      cancelled = true;
    };
  }, [wanted, failure]);

  return { items, error };
}
