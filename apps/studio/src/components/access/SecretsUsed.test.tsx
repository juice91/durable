import React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ secretsUsed: vi.fn() }));
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), ...mocks }));

import { SecretsUsed } from "./SecretsUsed";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";

beforeEach(() => {
  mocks.secretsUsed.mockReset();
});
afterEach(() => cleanup());

const used = (name: string, extra: object = {}) => ({ name, exists: true, draft: false, published: false, latest_version: 2, via: [], ...extra });

const item = (name: string) => document.querySelector(`[data-secret="${name}"]`);

describe("SecretsUsed", () => {
  it("lists the secrets with where they are named", async () => {
    mocks.secretsUsed.mockResolvedValue({
      secrets: [
        used("crm", { draft: true, published: true }),
        used("gone", { exists: false, draft: true }),
        used("child-key", { via: [{ workflow_id: "wf-2", name: "Child", version: 3 }] }),
      ],
    });
    render(<SecretsUsed kind="workflow" id="wf-1" />);
    expect(await screen.findByRole("region", { name: "Secrets used" })).toBeInTheDocument();
    expect(mocks.secretsUsed).toHaveBeenCalledWith("workflow", "wf-1", expect.anything());
    expect(item("crm")).toHaveTextContent("draft, v2");
    expect(item("gone")).toHaveTextContent("not stored");
    expect(item("child-key")).toHaveTextContent("through Child v3");
    expect(screen.getByRole("link", { name: "Child" })).toHaveAttribute("href", "/workflows/wf-2");
    await expectNoAxeViolations(document.body);
  }, AXE_TIMEOUT_MS);

  it.each([
    ["nothing is used", () => mocks.secretsUsed.mockResolvedValue({ secrets: [] })],
    ["it cannot be read", () => mocks.secretsUsed.mockRejectedValue(new Error("no"))],
  ])("shows nothing when %s", async (_name, arrange) => {
    arrange();
    const wrapper = vi.fn((content: React.ReactNode) => <div>{content}</div>);
    const { container } = render(<SecretsUsed kind="agent" id="a" wrapper={wrapper} />);
    await waitFor(() => expect(mocks.secretsUsed).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
    expect(wrapper).not.toHaveBeenCalled();
  });
});
