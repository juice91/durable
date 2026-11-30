/**
 * The knowledge base's Settings tab (docs/knowledge/images.md): the pdf_images control and "Re-extract
 * outdated documents", both off with the reason while the embedding model takes no images.
 */
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { KnowledgeBaseDetail } from "@/lib/knowledge";
import { SettingsTab } from "./SettingsTab";

function kb(extra: Partial<KnowledgeBaseDetail> = {}): KnowledgeBaseDetail {
  return {
    id: "kb1", tenant_id: "t1", name: "Datasheets", description: null, embedding_model: "test:hash", dimensions: 1536,
    chunking: { max_tokens: 512, overlap_tokens: 64, min_tokens: 40, chunker_version: 2 }, active_generation: 1, last_generation: 1,
    pending_generation: null, pending_embedding_model: null, pending_dimensions: null, status: "ready", error: null,
    created_at: "2026-11-14T10:00:00Z", updated_at: "2026-11-14T10:00:00Z", image_capable: true,
    ingest_tokens: 0, ingest_cost_usd: "0", ingest_requests: 0, ...extra,
  };
}

const imagesOn = (mode: "embedded" | "pages") => ({ chunking: { max_tokens: 512, overlap_tokens: 64, min_tokens: 40, extract: { pdf_images: mode } } });

let requests: Array<{ method: string; path: string; body: unknown }>;
let answer: (method: string, path: string, body: Record<string, unknown>) => { status?: number; body: unknown };

beforeEach(() => {
  requests = [];
  answer = (method, path, body) => {
    if (method === "PATCH") return { body: kb() };
    return { status: body.dry_run ? 200 : 202, body: { knowledge_base_id: "kb1", dry_run: Boolean(body.dry_run), chunker_version: 2, chunker_version_changed: false, selected: 3, started: body.dry_run ? 0 : 3, failed: 0, documents: [] } };
  };
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit = {}) => {
    const path = new URL(input).pathname.replace(/^\/api\/v1/, "");
    const method = (init.method ?? "GET").toUpperCase();
    const body = init.body ? JSON.parse(String(init.body)) : {};
    requests.push({ method, path, body });
    const result = answer(method, path, body);
    return new Response(JSON.stringify(result.body), { status: result.status ?? 200, headers: { "content-type": "application/json" } });
  }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function renderTab(detail: KnowledgeBaseDetail, mayEdit = true) {
  const onSaved = vi.fn();
  const onReextracted = vi.fn();
  render(<SettingsTab kb={detail} mayEdit={mayEdit} onSaved={onSaved} onReextracted={onReextracted} />);
  return { onSaved, onReextracted };
}

const radio = (name: RegExp) => screen.getByRole("radio", { name });
const save = () => screen.getByTestId("knowledge-images-save");
const reextract = () => screen.getByTestId("knowledge-settings-reextract");

describe("SettingsTab", () => {
  it("explains each mode and the cost, with the estimate command and its docs", () => {
    renderTab(kb());
    expect(radio(/^Off/)).toBeChecked();
    expect(radio(/^Embedded images/)).toHaveAccessibleDescription(/raster images/);
    expect(radio(/^Pages and images/)).toHaveAccessibleDescription(/figure caption/);
    const cost = screen.getByTestId("knowledge-images-cost");
    expect(cost).toHaveTextContent("one embedding request");
    expect(cost).toHaveTextContent("python -m eap_worker.kb_image_estimate --tenant t1 --knowledge-base kb1 --mode pages");
    expect(within(cost).getByRole("link", { name: /estimate/i })).toHaveAttribute("href", expect.stringContaining("knowledge-images/#turning-it-on-for-a-catalogue"));
    expect(save()).toBeDisabled(); // nothing changed yet
  });

  it("saves the picked mode with PATCH and says what happens to documents already there", async () => {
    const { onSaved } = renderTab(kb());
    fireEvent.click(radio(/^Pages and images/));
    fireEvent.click(save());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(requests).toEqual([{ method: "PATCH", path: "/knowledge-bases/kb1", body: { pdf_images: "pages" } }]);
    expect(screen.getByTestId("knowledge-images-saved")).toHaveTextContent(/re-extract/i);
  });

  it("shows the API's image_model_required refusal", async () => {
    answer = () => ({ status: 422, body: { detail: "Images need an image-capable embedding model. 'test:hash' is not listed in EAP_IMAGE_EMBEDDING_MODELS.", code: "image_model_required" } });
    const { onSaved } = renderTab(kb());
    fireEvent.click(radio(/^Embedded images/));
    fireEvent.click(save());
    expect(await screen.findByRole("alert")).toHaveTextContent("'test:hash' is not listed in EAP_IMAGE_EMBEDDING_MODELS");
    expect(onSaved).not.toHaveBeenCalled();
  });

  it("disables both with the reason when the embedding model takes no images", () => {
    renderTab(kb({ image_capable: false, embedding_model: "litellm:emb-small" }));
    const reason = screen.getByTestId("knowledge-images-unavailable");
    expect(reason).toHaveTextContent("litellm:emb-small");
    expect(reason).toHaveTextContent("EAP_IMAGE_EMBEDDING_MODELS");
    for (const option of screen.getAllByRole("radio")) expect(option).toBeDisabled();
    expect(save()).toBeDisabled();
    expect(reextract()).toBeDisabled();
    expect(reextract()).toHaveAccessibleDescription(/EAP_IMAGE_EMBEDDING_MODELS/);
  });

  it("still lets images be turned off when the model is no longer listed", async () => {
    const { onSaved } = renderTab(kb({ image_capable: false, ...imagesOn("pages") }));
    expect(radio(/^Pages and images/)).toBeChecked();
    expect(radio(/^Embedded images/)).toBeDisabled();
    expect(radio(/^Off/)).toBeEnabled();
    fireEvent.click(radio(/^Off/));
    fireEvent.click(save());
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    expect(requests[0].body).toEqual({ pdf_images: "off" });
    expect(reextract()).toBeDisabled();
  });

  it("re-extracts the outdated documents after the dry run's count", async () => {
    const { onReextracted } = renderTab(kb(imagesOn("pages")));
    fireEvent.click(reextract());
    const dialog = await screen.findByTestId("knowledge-reextract-dialog");
    await waitFor(() => expect(within(dialog).getByTestId("knowledge-reextract-count")).toHaveTextContent("3 documents"));
    fireEvent.click(within(dialog).getByTestId("knowledge-reextract-start"));
    await waitFor(() => expect(onReextracted).toHaveBeenCalled());
    expect(requests.map((r) => r.body)).toEqual([{ only_outdated: true, dry_run: true }, { only_outdated: true }]);
    expect(screen.getByTestId("knowledge-settings-reextract-note")).toHaveTextContent("Re-extract started for 3 documents.");
  });

  it("is read-only for someone who may not edit", () => {
    renderTab(kb(), false);
    for (const option of screen.getAllByRole("radio")) expect(option).toBeDisabled();
    expect(save()).toBeDisabled();
    expect(reextract()).toBeDisabled();
    expect(reextract()).toHaveAccessibleDescription(/permission/i);
  });
});
