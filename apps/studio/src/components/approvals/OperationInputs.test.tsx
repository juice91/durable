// The input fields of an operation card: what the approver supplies, and how the card sends it. A credential is typed into an
// uncontrolled masked input and read at the moment of approval; nothing else holds it.
import React from "react";
import "@testing-library/jest-dom";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/approvals", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/approvals")>()),
  decideToolApproval: vi.fn(),
  getApproval: vi.fn(),
  refreshPendingApprovals: vi.fn(async () => undefined),
  uploadCardFile: vi.fn(),
}));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/secrets")>()), listSecrets: vi.fn() }));
vi.mock("@/lib/attachments", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/attachments")>()), deleteAttachment: vi.fn(async () => undefined) }));

import { ApiError } from "@/lib/api";
import { decideToolApproval, getApproval, parseOperationCard, uploadCardFile, type OperationCardData, type OperationInputField } from "@/lib/approvals";
import { listSecrets } from "@/lib/secrets";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import { ApprovalCard, type ApprovalTarget } from "./ApprovalCard";
import { OperationCard } from "./OperationCard";
import { OperationInputs, type OperationInputsHandle } from "./OperationInputs";

const FAKE_VALUE = "fake-credential-0001";
const HASH = "c".repeat(64);

const field = (over: Partial<OperationInputField> & Pick<OperationInputField, "name" | "kind">): OperationInputField => ({
  label: over.name,
  required: true,
  choices: [],
  max_chars: null,
  max_bytes: null,
  accept: [],
  source: null,
  ...over,
});

const CARD: OperationCardData = {
  operation: "mcp_server.install",
  title: "Install server 'Search'",
  target: { kind: "mcp_server", id: "s1", name: "Search", studio_url: "/mcp-servers" },
  changes: [],
  effects: [],
  widens: [],
  warnings: [],
  undo: "remove it in Studio",
  needs: [],
  requested_by: { agent_id: "bot", agent_name: "Ops bot", run_id: "run-1", subject: "alice" },
  why: "Needed for search.",
  tier: 2,
  expires_at: "2099-01-01T00:00:00+00:00",
  inputs: [field({ name: "api_key", kind: "secret", label: "API key" })],
};

function target(card: OperationCardData, extra: Partial<Extract<ApprovalTarget, { kind: "tool" }>> = {}): Extract<ApprovalTarget, { kind: "tool" }> {
  return {
    kind: "tool",
    runId: "run-1",
    toolCallId: "call-1",
    toolName: "operations__propose",
    args: {},
    deadline: null,
    summary: null,
    card,
    cardHash: HASH,
    ...extra,
  };
}

const approve = () => screen.getByRole("button", { name: "Approve" });

beforeEach(() => {
  vi.mocked(decideToolApproval).mockReset();
  vi.mocked(decideToolApproval).mockResolvedValue(undefined as never);
  vi.mocked(getApproval).mockReset();
  vi.mocked(getApproval).mockResolvedValue({ card: CARD, card_hash: HASH } as never);
  vi.mocked(uploadCardFile).mockReset();
  vi.mocked(listSecrets).mockReset();
});
afterEach(() => {
  cleanup();
  window.localStorage.clear();
  window.sessionStorage.clear();
});

describe("the input fields of an operation card", () => {
  it("draws a masked field and never puts its value in the markup", () => {
    const { container } = render(<ApprovalCard approval={target(CARD)} onRefresh={vi.fn()} />);
    const input = screen.getByLabelText("API key") as HTMLInputElement;
    expect(input.type).toBe("password");
    fireEvent.change(input, { target: { value: FAKE_VALUE } });
    expect(input.value).toBe(FAKE_VALUE);
    expect(input.getAttribute("value")).toBeNull();
    expect(container.innerHTML).not.toContain(FAKE_VALUE);
  });

  it("every field keeps browsers and password managers from filling it in", () => {
    const card: OperationCardData = {
      ...CARD,
      tier: 3,
      inputs: [
        field({ name: "api_key", kind: "secret", label: "API key" }),
        field({ name: "header_auth", kind: "choice", label: "Authorization", choices: ["a"] }),
        field({ name: "note", kind: "text", label: "Note" }),
        field({ name: "confirm", kind: "confirm_name", label: "Server name" }),
      ],
    };
    render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    const secret = screen.getByLabelText("API key");
    expect(secret).toHaveAttribute("autocomplete", "new-password");
    expect(secret).toHaveAttribute("name", "secret-ref-api_key");
    for (const label of ["API key", "Authorization", "Note", "Server name"]) {
      const input = screen.getByLabelText(label);
      expect(input).toHaveAttribute("data-form-type", "other");
      expect(input).toHaveAttribute("data-1p-ignore", "true");
      expect(input).toHaveAttribute("data-lpignore", "true");
      expect(input.getAttribute("name")).not.toMatch(/password/i);
    }
  });

  it("the value is not in storage, a request before the approval or the card text", async () => {
    const { container } = render(<ApprovalCard approval={target(CARD)} onRefresh={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: FAKE_VALUE } });
    expect(JSON.stringify({ ...window.localStorage })).not.toContain(FAKE_VALUE);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(FAKE_VALUE);
    expect(vi.mocked(decideToolApproval)).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain(FAKE_VALUE);
    fireEvent.click(approve());
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledTimes(1));
    expect(JSON.stringify({ ...window.localStorage })).not.toContain(FAKE_VALUE);
    expect(JSON.stringify({ ...window.sessionStorage })).not.toContain(FAKE_VALUE);
  });

  it("approve sends inputs with the card hash, and the masked field is emptied once answered", async () => {
    const onDecided = vi.fn();
    render(<ApprovalCard approval={target(CARD)} onRefresh={vi.fn()} onDecided={onDecided} />);
    const input = screen.getByLabelText("API key") as HTMLInputElement;
    fireEvent.change(input, { target: { value: FAKE_VALUE } });
    fireEvent.click(approve());
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", "", HASH, { api_key: FAKE_VALUE }));
    await waitFor(() => expect(onDecided).toHaveBeenCalledWith("approved"));
    expect(input.value).toBe("");
  });

  it("approve is off until the required fields are filled and the name is typed", () => {
    const card: OperationCardData = {
      ...CARD,
      tier: 3,
      inputs: [field({ name: "api_key", kind: "secret", label: "API key" }), field({ name: "confirm", kind: "confirm_name", label: "Server name" })],
    };
    render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    expect(approve()).toBeDisabled();
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: FAKE_VALUE } });
    expect(approve()).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Server name"), { target: { value: "Sear" } });
    expect(approve()).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Server name"), { target: { value: "search" } });
    expect(approve()).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Server name"), { target: { value: "  Search " } });
    expect(approve()).toBeEnabled();
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: "" } });
    expect(approve()).toBeDisabled();
  });

  it("an optional field left empty is not sent and does not hold approve back", async () => {
    const card: OperationCardData = { ...CARD, inputs: [field({ name: "note", kind: "text", label: "Note", required: false })] };
    render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    expect(screen.getByText("(optional)")).toBeInTheDocument();
    expect(approve()).toBeEnabled();
    fireEvent.click(approve());
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", "", HASH));
  });

  it("a pick lists secret names only", async () => {
    vi.mocked(listSecrets).mockResolvedValue([
      { name: "zeta_key", created_at: "", updated_at: "", tags: ["env:prod"] },
      { name: "alpha_key", created_at: "", updated_at: "" },
    ]);
    const card: OperationCardData = { ...CARD, inputs: [field({ name: "header_auth", kind: "choice", label: "Authorization", source: "secrets" })] };
    const { container } = render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    await screen.findByRole("option", { name: "alpha_key" });
    const options = screen.getAllByRole("option").map((option) => option.textContent);
    expect(options).toEqual(["Choose…", "alpha_key", "zeta_key"]);
    expect(container.textContent).not.toContain("env:prod");
    expect(approve()).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Authorization"), { target: { value: "alpha_key" } });
    expect(approve()).toBeEnabled();
    fireEvent.click(approve());
    await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", "", HASH, { header_auth: "alpha_key" }));
  });

  it("a choice with its own list offers that list", () => {
    const card: OperationCardData = { ...CARD, inputs: [field({ name: "kind", kind: "choice", label: "Type", choices: ["pdf", "markdown"] })] };
    render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual(["Choose…", "pdf", "markdown"]);
    expect(listSecrets).not.toHaveBeenCalled();
  });

  describe("a file", () => {
    const FILE_CARD: OperationCardData = {
      ...CARD,
      operation: "kb.document_upload",
      inputs: [field({ name: "file", kind: "file", label: "Document", accept: ["application/pdf", "text/plain"], max_bytes: 1024 })],
    };

    it("is uploaded on pick and the card sends the id", async () => {
      vi.mocked(uploadCardFile).mockResolvedValue({ id: "att-1" });
      render(<ApprovalCard approval={target(FILE_CARD)} onRefresh={vi.fn()} />);
      expect(approve()).toBeDisabled();
      const file = new File(["hello"], "notes.txt", { type: "text/plain" });
      fireEvent.change(screen.getByLabelText("Document"), { target: { files: [file] } });
      await screen.findByText(/Ready: notes\.txt/);
      expect(uploadCardFile).toHaveBeenCalledWith(file);
      // "Ready" is drawn by the field; the card learns of it in an effect and enables Approve one render later.
      await waitFor(() => expect(approve()).toBeEnabled());
      fireEvent.click(approve());
      await waitFor(() => expect(decideToolApproval).toHaveBeenCalledWith("run-1", "call-1", "approve", "", HASH, { file: "att-1" }));
    });

    it("over the limit or of another type is refused on the card, before any upload", () => {
      render(<ApprovalCard approval={target(FILE_CARD)} onRefresh={vi.fn()} />);
      const big = new File([new Uint8Array(2048)], "big.txt", { type: "text/plain" });
      fireEvent.change(screen.getByLabelText("Document"), { target: { files: [big] } });
      expect(screen.getByTestId("operation-input-error-file")).toHaveTextContent("big.txt is too large (2 KB). The limit is 1 KB.");
      const image = new File(["x"], "pic.png", { type: "image/png" });
      fireEvent.change(screen.getByLabelText("Document"), { target: { files: [image] } });
      expect(screen.getByTestId("operation-input-error-file")).toHaveTextContent("pic.png is not a file type this card accepts (application/pdf, text/plain).");
      expect(uploadCardFile).not.toHaveBeenCalled();
      expect(approve()).toBeDisabled();
    });

    it("a failed upload says so and leaves approve off", async () => {
      vi.mocked(uploadCardFile).mockRejectedValue(new ApiError(413, "notes.txt is too large for the server's attachment limit."));
      render(<ApprovalCard approval={target(FILE_CARD)} onRefresh={vi.fn()} />);
      fireEvent.change(screen.getByLabelText("Document"), { target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] } });
      expect(await screen.findByTestId("operation-input-error-file")).toHaveTextContent("too large for the server's attachment limit");
      expect(approve()).toBeDisabled();
    });
  });

  it("tier 3 says who may approve and when it expires", () => {
    render(<OperationCard card={{ ...CARD, tier: 3 }} toolCallId="call-1" />);
    const line = screen.getByTestId("operation-tier-call-1");
    expect(line).toHaveTextContent("Only the signed-in person this Bot acts for can approve this; it expires");
    expect(line).not.toHaveTextContent("Tier 3");
  });

  it.each([
    ["tier3_needs_person", 403, "Only the signed-in person this Bot acts for can approve this."],
    ["approve_in_studio", 403, "Open it in Approvals in Studio to answer it."],
    ["input_required", 422, "A required field is empty."],
    ["input_invalid", 422, "One of the values is not accepted."],
  ])("%s is said in words and the card stays with what was typed", async (code, status, words) => {
    const error = new ApiError(status, "raw server text");
    error.apiCode = code;
    vi.mocked(decideToolApproval).mockRejectedValue(error);
    const onRefresh = vi.fn();
    render(<ApprovalCard approval={target(CARD)} onRefresh={onRefresh} />);
    const input = screen.getByLabelText("API key") as HTMLInputElement;
    fireEvent.change(input, { target: { value: FAKE_VALUE } });
    fireEvent.click(approve());
    await waitFor(() => expect(screen.getByTestId("approval-error-tool-call-1")).toHaveTextContent(words));
    expect(screen.getByTestId("approval-error-tool-call-1")).not.toHaveTextContent("raw server text");
    expect(screen.getByTestId("operation-card-call-1")).toBeInTheDocument();
    expect(input.value).toBe(FAKE_VALUE);
    expect(onRefresh).not.toHaveBeenCalled();
  });

  it("card_not_open is said in words and the card is read again", async () => {
    const error = new ApiError(409, "raw server text");
    error.apiCode = "card_not_open";
    vi.mocked(decideToolApproval).mockRejectedValue(error);
    const onRefresh = vi.fn();
    const onConflict = vi.fn();
    render(<ApprovalCard approval={target(CARD)} onRefresh={onRefresh} onConflict={onConflict} />);
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: FAKE_VALUE } });
    fireEvent.click(approve());
    await waitFor(() => expect(screen.getByTestId("approval-error-tool-call-1")).toHaveTextContent("This card is no longer open"));
    expect(onConflict).toHaveBeenCalled();
    expect(onRefresh).toHaveBeenCalled();
  });

  it("a host that decides through a chat stream sends the person to Approvals instead of drawing the fields", () => {
    const submit = vi.fn(async () => undefined);
    render(<ApprovalCard approval={target(CARD)} onRefresh={vi.fn()} submit={submit} />);
    expect(screen.queryByLabelText("API key")).toBeNull();
    expect(screen.getByTestId("approval-answer-in-studio-tool-call-1")).toHaveTextContent("cannot be answered in the chat");
    expect(screen.getByRole("link", { name: "open it in Approvals" })).toHaveAttribute("href", expect.stringContaining("/approvals?approval=run-1"));
    expect(approve()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Deny" })).toBeEnabled();
  });

  it("a card without inputs renders as before", () => {
    render(<ApprovalCard approval={target({ ...CARD, inputs: [] })} onRefresh={vi.fn()} />);
    expect(screen.queryByTestId("operation-inputs")).toBeNull();
    expect(approve()).toBeEnabled();
  });

  it("collect reads the masked value on demand and clear empties it", () => {
    const ref = React.createRef<OperationInputsHandle>();
    render(<OperationInputs ref={ref} fields={CARD.inputs ?? []} targetName="Search" onChange={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("API key"), { target: { value: FAKE_VALUE } });
    expect(ref.current?.collect()).toEqual({ api_key: FAKE_VALUE });
    act(() => ref.current?.clear());
    expect(ref.current?.collect()).toEqual({});
    expect((screen.getByLabelText("API key") as HTMLInputElement).value).toBe("");
  });

  it("the card's fields are parsed bounded: unknown kinds are dropped and at most eight are kept", () => {
    const base = { ...CARD, inputs: undefined } as unknown as Record<string, unknown>;
    const many = Array.from({ length: 12 }, (_, index) => ({ name: `f${index}`, kind: "text", label: `F${index}`, required: true }));
    const parsed = parseOperationCard({ ...base, inputs: [{ name: "x", kind: "wat" }, 7, ...many] });
    expect(parsed?.inputs).toHaveLength(8);
    expect(parsed?.inputs?.[0]).toMatchObject({ name: "f0", kind: "text", required: true, choices: [], source: null });
    expect(parseOperationCard(base)?.inputs).toEqual([]);
  });

  it("a card with every kind of field has no axe violations", async () => {
    vi.mocked(listSecrets).mockResolvedValue([{ name: "alpha_key", created_at: "", updated_at: "" }]);
    const card: OperationCardData = {
      ...CARD,
      tier: 3,
      inputs: [
        field({ name: "api_key", kind: "secret", label: "API key" }),
        field({ name: "note", kind: "text", label: "Note", required: false, max_chars: 100 }),
        field({ name: "header_auth", kind: "choice", label: "Authorization", source: "secrets" }),
        field({ name: "file", kind: "file", label: "Document", accept: ["application/pdf"], max_bytes: 1024 }),
        field({ name: "confirm", kind: "confirm_name", label: "Server name" }),
      ],
    };
    const { container } = render(<ApprovalCard approval={target(card)} onRefresh={vi.fn()} />);
    await screen.findByRole("option", { name: "alpha_key" });
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
