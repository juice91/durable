// The run view against the real runs client (only fetch is stubbed): what the client throws is what the view checks.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("next/link", () => ({ default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => <a href={href} {...rest}>{children}</a> }));

import { WorkflowRunView } from "./WorkflowRunView";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("WorkflowRunView errors", () => {
  it("says Run not found when reading the run answers 404", async () => {
    // The stream never answers, so only getRun's error can tell the view the run is missing.
    vi.stubGlobal("fetch", vi.fn((url: string) =>
      String(url).endsWith("/stream")
        ? new Promise<Response>(() => undefined)
        : Promise.resolve(new Response(JSON.stringify({ detail: "Run not found" }), { status: 404 }))));
    render(<WorkflowRunView runId="run-1" workflowId="wf-1" />);
    expect(await screen.findByText(/Run not found\./)).toBeInTheDocument();
  });
});
