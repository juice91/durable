/** The editor's Memory step, "Shared memory": pick stores and a mode, at most 5, written to `memory.shared`. */
import React from "react";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/knowledge", () => ({ listEmbeddingModels: vi.fn(async () => []) }));
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(() => new Promise(() => undefined)), fetchModels: vi.fn(async () => []) };
});
vi.mock("@/lib/memoryStores", () => ({ listMemoryStores: vi.fn() }));

import type { AgentSpec } from "@/lib/api";
import { listMemoryStores, type MemoryStore } from "@/lib/memoryStores";
import { memoryProblems, memoryStatus, memorySummaryLines, memoryValue } from "../knowledgeMemory";
import { MemoryStep } from "./MemoryStep";
import type { StepProps } from "./types";

const uuid = (n: number) => `${String(n).repeat(8)}-${String(n).repeat(4)}-4${String(n).repeat(3)}-8${String(n).repeat(3)}-${String(n).repeat(12)}`;
const STORES = [1, 2, 3, 4, 5, 6].map((n) => ({ id: uuid(n), name: `Store ${n}`, description: null, archived: false }) as MemoryStore);

let written: AgentSpec;

function Host({ initial }: { initial: object }) {
  const [spec, setSpec] = React.useState({ name: "Bot", ...initial } as unknown as AgentSpec);
  written = spec;
  const props = { spec, draft: { inputProcessors: [] }, onSpecChange: (part: object) => setSpec((old) => ({ ...old, ...part }) as AgentSpec) };
  return <MemoryStep {...(props as unknown as StepProps)} />;
}

const shared = () => (written as { memory?: { shared?: unknown } }).memory?.shared;

async function pick(name: string) {
  fireEvent.click(await screen.findByRole("combobox", { name: "Add a shared memory store" }));
  fireEvent.click(await screen.findByRole("option", { name }));
}

beforeEach(() => {
  vi.mocked(listMemoryStores).mockResolvedValue(STORES);
});
afterEach(() => cleanup());

describe("Memory step: shared memory", () => {
  it("attaches a store as read, changes its mode, and removes it again", async () => {
    render(<Host initial={{ memory: {} }} />);
    await pick("Store 1");
    expect(shared()).toEqual([{ store_id: uuid(1), mode: "read" }]);
    const row = screen.getByTestId("shared-memory-ref-0");
    expect(row).toHaveTextContent("Store 1");
    fireEvent.click(within(row).getByRole("combobox", { name: "Mode for Store 1" }));
    fireEvent.click(await screen.findByRole("option", { name: "Read and write" }));
    expect(shared()).toEqual([{ store_id: uuid(1), mode: "read_write" }]);
    fireEvent.click(within(row).getByRole("button", { name: "Remove Store 1" }));
    expect((written as { memory?: object }).memory).toEqual({}); // the key is left out while empty
  });

  it("offers only stores not attached yet, and no more than five", async () => {
    render(<Host initial={{ memory: { shared: [1, 2, 3, 4].map((n) => ({ store_id: uuid(n), mode: "read" })) } }} />);
    fireEvent.click(await screen.findByRole("combobox", { name: "Add a shared memory store" }));
    await screen.findByRole("option", { name: "Store 5" });
    expect(screen.queryByRole("option", { name: "Store 1" })).toBeNull();
    fireEvent.click(screen.getByRole("option", { name: "Store 5" }));
    expect((shared() as unknown[]).length).toBe(5);
    expect(screen.getByRole("combobox", { name: "Add a shared memory store" })).toBeDisabled();
    expect(screen.getByText(/at most 5 stores/i)).toBeInTheDocument();
  });

  it("keeps and marks a stored attachment the list no longer has", async () => {
    render(<Host initial={{ memory: { shared: [{ store_id: uuid(9), mode: "read" }] } }} />);
    const row = await screen.findByTestId("shared-memory-ref-0");
    await waitFor(() => expect(row).toHaveTextContent("Archived, deleted or not readable by you"));
    expect(row).toHaveTextContent(uuid(9));
  });

  it("says why the stores could not be loaded", async () => {
    vi.mocked(listMemoryStores).mockRejectedValue(new Error("down"));
    render(<Host initial={{ memory: {} }} />);
    expect(await screen.findByTestId("shared-memory-error")).toHaveTextContent("down");
  });
});

describe("memory.shared in the spec helpers", () => {
  const ref = (n: number) => ({ store_id: uuid(n), mode: "read" as const });
  const spec = (memory: object) => ({ memory }) as unknown as AgentSpec;

  it("is written in the API's dump shape and left out while empty", () => {
    expect(memoryValue({ shared: [{ store_id: uuid(1) }] })).toEqual({ shared: [ref(1)] });
    expect(memoryValue({ shared: [] })).toEqual({});
  });

  it("refuses more than five stores and one attached twice", () => {
    expect(memoryProblems(spec({ shared: [1, 2, 3, 4, 5, 6].map(ref) })).map((p) => p.message)).toContain("At most 5 shared memory stores per agent");
    expect(memoryProblems(spec({ shared: [ref(1), ref(1)] })).map((p) => p.message)).toContain("A shared memory store is attached more than once");
  });

  it("shows in the status line and the Config panel", () => {
    const attached = spec({ shared: [ref(1), { store_id: uuid(2), mode: "read_write" }] });
    expect(memoryStatus(attached).text).toBe("History 20 · Shared 2");
    expect(memorySummaryLines(attached)).toContainEqual(["Shared memory", "2 stores, 1 writable"]);
  });
});
