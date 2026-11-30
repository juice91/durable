import React from "react";
import { cleanup, render, screen, waitFor, within, fireEvent } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchKnowledgeImage, searchKnowledgeBase } from "@/lib/knowledge";
import { SearchTab } from "./SearchTab";

vi.mock("@/lib/knowledge", async (original) => ({
  ...(await original<typeof import("@/lib/knowledge")>()),
  searchKnowledgeBase: vi.fn(),
  fetchKnowledgeImage: vi.fn(),
}));
vi.mock("./useKnowledgePermissions", () => ({ useKnowledgePermissions: () => ({ can: () => true }) }));

const SHA = "ab".repeat(32);
const PATH = `/api/v1/knowledge-bases/kb1/images/${SHA}`;
const base = { kb_id: "kb1", document_id: "d1", document_key: "ds.pdf", doc_version: 1, url: null, ref: "kb:ds.pdf" };
const hits = [
  { ...base, n: 1, chunk_id: "c1", title: "Pins", score: 0.7, content: "Pin description." },
  {
    ...base, n: 2, chunk_id: "c2", title: "Datasheet, page 12", score: 0.2, content: "Figure 7-1. Block Diagram",
    kind: "image" as const, page: 12,
    image: { sha256: SHA, url: PATH, media_type: "image/png", width: 1224, height: 1584, caption: "Figure 7-1. Block Diagram" },
  },
];

async function search() {
  render(<SearchTab kbId="kb1" />);
  fireEvent.change(screen.getByTestId("knowledge-search-query"), { target: { value: "block diagram" } });
  fireEvent.click(screen.getByTestId("knowledge-search-submit"));
  return screen.findAllByTestId("knowledge-search-result");
}

describe("image results of the search tester", () => {
  beforeEach(() => {
    vi.mocked(searchKnowledgeBase).mockResolvedValue({
      status: "completed", runId: "r1", traceId: null,
      result: { knowledge_base_id: "kb1", embedding_model: "test:hash", hits },
    });
    URL.createObjectURL = vi.fn(() => "blob:thumb");
    URL.revokeObjectURL = vi.fn();
  });
  afterEach(() => {
    cleanup();
    vi.resetAllMocks();
  });

  it("shows a thumbnail with the caption and page, fetched through the authorised path", async () => {
    vi.mocked(fetchKnowledgeImage).mockResolvedValue(new Blob(["png"], { type: "image/png" }));
    const results = await search();
    expect(within(results[0]).queryByTestId("knowledge-search-image")).toBeNull();
    const image = await within(results[1]).findByTestId("knowledge-image");
    expect(image).toHaveAttribute("src", "blob:thumb");
    expect(image).toHaveAttribute("alt", "Figure 7-1. Block Diagram");
    expect(within(results[1]).getByTestId("knowledge-search-image")).toHaveTextContent("Image · page 12");
    expect(vi.mocked(fetchKnowledgeImage).mock.calls[0][0]).toBe(PATH);
    cleanup();
    await waitFor(() => expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:thumb"));
  });

  it("says so when the image cannot be loaded", async () => {
    vi.mocked(fetchKnowledgeImage).mockRejectedValue(new Error("410"));
    const results = await search();
    expect(await within(results[1]).findByTestId("knowledge-image-unavailable")).toBeInTheDocument();
  });
});

describe("fetchKnowledgeImage", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("never sends the bearer anywhere but the image route", async () => {
    const real = await vi.importActual<typeof import("@/lib/knowledge")>("@/lib/knowledge");
    const fetched = vi.fn(async () => new Response("png"));
    vi.stubGlobal("fetch", fetched);
    for (const path of ["https://evil.example/x.png", "/api/v1/runs", `${PATH}/../../runs`, `//evil.example${PATH}`]) {
      await expect(real.fetchKnowledgeImage(path)).rejects.toThrow("Not a knowledge base image");
    }
    expect(fetched).not.toHaveBeenCalled();
    await real.fetchKnowledgeImage(PATH);
    expect(String((fetched.mock.calls[0] as unknown[])[0])).toContain(PATH);
  });
});
