import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
vi.mock("next/navigation", async () => (await import("@/test/nextRouterMock")).navigationModule);
vi.mock("next/link", () => ({
  default: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

import { ConnectApprovePage } from "./ConnectApprovePage";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const view = (over: Record<string, unknown> = {}) => ({
  request_id: "r1", client_name: "Chat product", redirect_host: "chat.example.test", scopes: ["architect"], resource: "x", same_browser: true, expires_at: "2026-12-06T10:00:00Z", ...over,
});

let calls: Array<{ url: string; body: unknown }>;
let lookup: () => Response;
let decide: () => Response;
let replace: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  calls = [];
  lookup = () => json(view());
  decide = () => json({ grant_id: "g1", redirect_to: null }, 201);
  replace = vi.fn();
  vi.stubGlobal("location", { hostname: "localhost", origin: "http://localhost", href: "http://localhost/connect/approve", pathname: "/connect/approve", search: "", replace });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: unknown, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
      return url.endsWith("/lookup") ? lookup() : decide();
    }),
  );
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

async function enter(code = "abcd-efgh") {
  render(<ConnectApprovePage />);
  fireEvent.change(screen.getByLabelText("Enter the code"), { target: { value: code } });
  fireEvent.click(screen.getByTestId("connect-look-up"));
}

describe("ConnectApprovePage", () => {
  it("asks for the code first", () => {
    render(<ConnectApprovePage />);
    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Approve a connection");
    expect(screen.getByText("Enter the code")).toBeTruthy();
    expect(screen.getByTestId("connect-look-up")).toBeDisabled();
  });

  it("shows who asks and for what, and approves with the ticked scopes", async () => {
    await enter();
    await screen.findByText("Chat product wants to connect");
    expect(screen.getByText(/chat\.example\.test/)).toBeTruthy();
    expect(screen.getByText("Talk to the Architect, read this workspace (agents, workflows, runs with their input and output, knowledge, shared memory and approvals), approve the publish cards of workflows designed in this chat, and start published workflows or change schedules after you approve each one")).toBeTruthy();
    expect(screen.queryByTestId("connect-other-browser")).toBeNull();
    fireEvent.click(screen.getByTestId("connect-approve"));
    await screen.findByTestId("connect-approved");
    expect(calls[1]).toEqual({ url: expect.stringContaining("/requests/r1/approve"), body: { scopes: ["architect"] } });
  });

  it("cannot approve with nothing ticked", async () => {
    await enter();
    fireEvent.click(await screen.findByRole("checkbox"));
    expect(screen.getByTestId("connect-approve")).toBeDisabled();
  });

  it("warns when this is not the browser that opened the chat product's page", async () => {
    lookup = () => json(view({ same_browser: false }));
    await enter();
    await screen.findByTestId("connect-other-browser");
  });

  const back = "https://chat.example.test/cb?code=fake-code&state=st&iss=https%3A%2F%2Feap.example.test";

  it("returns to the app with exactly the redirect the approval answered with", async () => {
    decide = () => json({ grant_id: "g1", redirect_to: back }, 201);
    await enter();
    fireEvent.click(await screen.findByTestId("connect-approve"));
    expect(await screen.findByRole("status")).toHaveTextContent("Approved. Returning to chat.example.test…");
    await waitFor(() => expect(replace).toHaveBeenCalledWith(back));
  });

  it("without a redirect, says to go back to the app's tab and stays", async () => {
    await enter();
    fireEvent.click(await screen.findByTestId("connect-approve"));
    expect(await screen.findByTestId("connect-approved")).toHaveTextContent(
      "Approved. Go back to the app's Durable tab, which keeps waiting and finishes the connection by itself.",
    );
    expect(replace).not.toHaveBeenCalled();
  });

  it("never follows a redirect that is not a web address", async () => {
    decide = () => json({ grant_id: "g1", redirect_to: "javascript:alert(1)" }, 201);
    await enter();
    fireEvent.click(await screen.findByTestId("connect-approve"));
    await screen.findByTestId("connect-approved");
    expect(replace).not.toHaveBeenCalled();
  });

  it("returns to the app after a denial in the same browser", async () => {
    const denied = "https://chat.example.test/cb?error=access_denied&state=st";
    decide = () => json({ redirect_to: denied });
    await enter();
    fireEvent.click(await screen.findByTestId("connect-deny"));
    expect(await screen.findByRole("status")).toHaveTextContent("Denied. Returning to chat.example.test…");
    await waitFor(() => expect(replace).toHaveBeenCalledWith(denied));
  });

  it("denies", async () => {
    decide = () => new Response(null, { status: 204 });
    await enter();
    fireEvent.click(await screen.findByTestId("connect-deny"));
    await screen.findByTestId("connect-denied");
    expect(calls[1].url).toContain("/requests/r1/deny");
  });

  it.each([
    [404, "That code is not valid, or it has expired."],
    [429, "Too many attempts, try again in 15 minutes."],
  ])("explains a %s from the lookup", async (status, text) => {
    lookup = () => json({ code: "x", detail: "x" }, status);
    await enter();
    await waitFor(() => expect(screen.getByTestId("connect-error").textContent).toContain(text));
    expect(screen.getByTestId("connect-code-form")).toBeTruthy();
  });

  it("explains a request that was decided already", async () => {
    decide = () => json({ code: "request_already_decided", detail: "x" }, 409);
    await enter();
    fireEvent.click(await screen.findByTestId("connect-approve"));
    await waitFor(() => expect(screen.getByTestId("connect-error").textContent).toContain("already decided"));
  });
});
