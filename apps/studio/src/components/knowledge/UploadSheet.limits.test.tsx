// The upload Sheet states and pre-checks the caps this deployment enforces (GET /knowledge-upload-limits), not the
// defaults of EAP_KB_MAX_DOCUMENT_BYTES and the structured and binary caps.
import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { uploadCapsText } from "@/lib/knowledge";
import { UploadSheet } from "./UploadSheet";

const MiB = 1024 * 1024;
let limits: () => Response;
let puts: string[];
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
const answer = (text: number, structured: number, binary: number) => () => json({ text_bytes: text, structured_bytes: structured, binary_bytes: binary });

beforeEach(() => {
  puts = [];
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer test");
  vi.stubGlobal("fetch", vi.fn(async (input: string, init: RequestInit = {}) => {
    const path = new URL(input).pathname.replace(/^\/api\/v1/, "");
    if (path === "/knowledge-upload-limits") return limits();
    if ((init.method ?? "GET").toUpperCase() === "PUT") {
      puts.push(path.split("/").pop()!);
      return json({ document: { id: "d1", latest_version: 1 }, run_id: "r1" });
    }
    return json({ items: [] });
  }));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function open() {
  render(<UploadSheet open onOpenChange={() => undefined} kbId="kb1" kbName="Acme" onUploaded={() => undefined} />);
  return screen.getByTestId("knowledge-upload-sheet");
}
const hint = (sheet: HTMLElement) => within(sheet).getByTestId("knowledge-upload-formats");
const drop = (sheet: HTMLElement, files: File[]) =>
  fireEvent.drop(within(sheet).getByTestId("knowledge-upload-dropzone"), { dataTransfer: { files } });
const statuses = (sheet: HTMLElement) => within(sheet).queryAllByTestId("knowledge-upload-file").map((r) => r.getAttribute("data-status"));
const sized = (name: string, size: number) => new File(["x".repeat(size)], name);

describe("UploadSheet: the deployment's upload caps", () => {
  it("states raised caps and accepts a file the default cap would refuse", async () => {
    limits = answer(8 * MiB, 3 * MiB, 40 * MiB);
    const sheet = open();
    await waitFor(() => expect(hint(sheet)).toHaveTextContent("Text up to 8 MiB, YAML and JSON up to 3 MiB, PDF up to 40 MiB."));
    drop(sheet, [sized("big.md", 6 * MiB)]);
    expect(statuses(sheet)).toEqual(["ready"]);
    fireEvent.click(within(sheet).getByTestId("knowledge-upload-submit"));
    await waitFor(() => expect(puts).toEqual(["big.md"]));
  });

  it("states lowered caps and refuses a file over them before sending", async () => {
    limits = answer(MiB, MiB / 2, 2 * MiB);
    const sheet = open();
    await waitFor(() => expect(hint(sheet)).toHaveTextContent("Text up to 1 MiB, YAML and JSON up to 0.5 MiB, PDF up to 2 MiB."));
    drop(sheet, [sized("big.md", MiB + 1), sized("big.json", MiB / 2 + 1)]);
    expect(statuses(sheet)).toEqual(["refused", "refused"]);
    expect(within(sheet).getByText("The file is larger than 1 MiB.")).toBeInTheDocument();
    expect(within(sheet).getByText("The file is larger than 0.5 MiB.")).toBeInTheDocument();
    expect(puts).toEqual([]);
  });

  it("refuses pasted text over the cap, counted on the encoded body", async () => {
    limits = answer(1024, 1024, 2048);
    const sheet = open();
    await waitFor(() => expect(hint(sheet)).toHaveTextContent("Text up to 1 KiB"));
    fireEvent.mouseDown(within(sheet).getByTestId("knowledge-upload-tab-paste"), { button: 0 });
    fireEvent.change(within(sheet).getByLabelText(/Document key/i), { target: { value: "n.md" } });
    fireEvent.change(within(sheet).getByLabelText(/^Text$|Content/i), { target: { value: "x".repeat(2000) } });
    fireEvent.submit(within(sheet).getByLabelText(/Document key/i).closest("form")!);
    expect(await within(sheet).findByText("The upload is larger than 1 KiB once encoded (JSON).")).toBeInTheDocument();
    expect(puts).toEqual([]);
  });

  it("states no number and leaves the check to the API when the caps cannot be read", async () => {
    limits = () => json({ detail: "boom" }, 500);
    const sheet = open();
    await waitFor(() => expect(hint(sheet)).toHaveTextContent("The server checks each file's size."));
    expect(hint(sheet)).not.toHaveTextContent("MiB");
    drop(sheet, [sized("big.md", 6 * MiB)]);
    expect(statuses(sheet)).toEqual(["ready"]);
    fireEvent.click(within(sheet).getByTestId("knowledge-upload-submit"));
    await waitFor(() => expect(puts).toEqual(["big.md"]));
  });

  it("never overstates a cap that is not a whole number of MiB", () => {
    expect(uploadCapsText({ text: 7_900_000, structured: 2 * MiB, binary: 25.5 * MiB })).toBe(
      "Text up to 7.5 MiB, YAML and JSON up to 2 MiB, PDF up to 25.5 MiB.",
    );
  });
});
