import { seg, withQuery } from "./query";

/** A memory store page's tabs. Records is the default and is left out of URLs. */
export const MEMORY_STORE_TABS = ["records", "search", "access"] as const;
export type MemoryStoreTab = (typeof MEMORY_STORE_TABS)[number];
export const MEMORY_STORE_TAB_PARAM = "tab";
/** The open record Sheet's record id (`/memory/:id?record=<id>`). */
export const MEMORY_RECORD_PARAM = "record";
/** The trace Sheet's tab parameter on a memory store page (`tab` is the page's own). */
export const MEMORY_TRACE_TAB_PARAM = "traceTab";

export function parseMemoryStoreTab(raw: string | null | undefined): MemoryStoreTab {
  return raw === "search" || raw === "access" ? raw : "records";
}

export const memoryStoreRoutes = {
  /** `/memory`: the shared memory stores list. */
  memoryStores: (): string => "/memory",
  /** `/memory/:id[?tab=search|access][&record=<record id>]`: one shared memory store. */
  memoryStore: (id: string, { tab = null, record = null }: { tab?: MemoryStoreTab | null; record?: string | null } = {}): string =>
    withQuery(`/memory/${seg(id)}`, {
      [MEMORY_STORE_TAB_PARAM]: tab && tab !== "records" ? tab : null,
      [MEMORY_RECORD_PARAM]: record || null,
    }),
};
