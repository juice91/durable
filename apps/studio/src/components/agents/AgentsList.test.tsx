import { describe, it, expect, beforeEach, vi } from "vitest";
import React from "react";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom";
import type { AgentSpec } from "@/lib/api";
import { routes } from "@/lib/routes";
import { AgentsListUI } from "./AgentsList";

// SL.6: the list is a DataList whose rows link to the agent's chat (no onSelect callback any more).
const spec = (instructions: string): AgentSpec => ({ spec_version: 1, name: "x", instructions, model: { provider: "openai", name: "gpt-4.1" }, tools: [] });

beforeEach(() => window.localStorage.clear());

describe("AgentsListUI", () => {
  it("renders empty state when no agents", () => {
    render(<AgentsListUI agents={[]} />);
    expect(screen.getByText("No agents yet")).toBeInTheDocument();
    expect(screen.getByText("Create your first agent to get started.")).toBeInTheDocument();
  });

  it("renders agents list", () => {
    const agents = [
      { id: "1", name: "Agent One", latest_version: 1 },
      { id: "2", name: "Agent Two", latest_version: null },
    ];
    render(<AgentsListUI agents={agents} />);

    expect(screen.getByText("Agent One")).toBeInTheDocument();
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(screen.getByText("Agent Two")).toBeInTheDocument();
    expect(screen.getByText("Draft only")).toBeInTheDocument();
  });

  it("a row links to the agent's chat", () => {
    render(<AgentsListUI agents={[{ id: "abc", name: "Test", latest_version: null }]} />);
    expect(screen.getByRole("link", { name: "Test" })).toHaveAttribute("href", routes.agentChat("abc"));
  });

  it("ArrowDown from the search moves to the first row's link", () => {
    render(<AgentsListUI agents={[{ id: "abc", name: "Test", latest_version: null }]} />);
    fireEvent.keyDown(screen.getByRole("searchbox", { name: "Search agents" }), { key: "ArrowDown" });
    expect(screen.getByRole("link", { name: "Test" })).toHaveFocus();
  });

  it("the compact view shows cards that link to chat, and is remembered", () => {
    render(<AgentsListUI agents={[{ id: "abc", name: "Test", latest_version: null, draft_spec: spec("Answers questions") }]} />);
    fireEvent.click(screen.getByRole("radio", { name: "Compact" }));
    const card = screen.getByTestId("agent-card");
    expect(card).toHaveAttribute("href", routes.agentChat("abc"));
    expect(within(card).getByText("Answers questions")).toBeInTheDocument();
    expect(window.localStorage.getItem("studio.agents.view")).toBe("compact");
  });
});

describe("AgentsListUI search", () => {
  const agents = [
    { id: "1", name: "Support Bot", latest_version: 2 },
    { id: "2", name: "Billing Helper", latest_version: null, draft_spec: spec("Handles invoices") },
    { id: "3", name: "support triage", latest_version: 1 },
  ];

  it("filters by name or instructions, case-insensitively, and shows the count", async () => {
    render(<AgentsListUI agents={agents} />);
    const search = screen.getByRole("searchbox", { name: "Search agents" });
    expect(screen.getByTestId("agents-count")).toHaveTextContent("3 agents");
    fireEvent.change(search, { target: { value: "  SUPPORT " } });
    await waitFor(() => expect(screen.queryByText("Billing Helper")).not.toBeInTheDocument());
    expect(screen.getByText("Support Bot")).toBeInTheDocument();
    expect(screen.getByText("support triage")).toBeInTheDocument();
    expect(screen.getByTestId("agents-count")).toHaveTextContent("2 of 3 agents");
    fireEvent.change(search, { target: { value: "invoices" } });
    await waitFor(() => expect(screen.getByTestId("agents-count")).toHaveTextContent("1 of 3 agents"));
    expect(screen.getByText("Billing Helper")).toBeInTheDocument();
  });

  it("the compact view has the same search box, with its clear button and /", async () => {
    render(<AgentsListUI agents={agents} />);
    fireEvent.click(screen.getByRole("radio", { name: "Compact" }));
    const search = screen.getByRole("searchbox", { name: "Search agents" });
    await act(async () => {}); // the shortcut listener attaches in an effect
    fireEvent.keyDown(document.body, { key: "/" });
    expect(search).toHaveFocus();
    fireEvent.change(search, { target: { value: "invoices" } });
    await waitFor(() => expect(screen.getAllByTestId("agent-card")).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    await waitFor(() => expect(screen.getAllByTestId("agent-card")).toHaveLength(3));
    window.localStorage.removeItem("studio.agents.view");
  });

  it("shows a no-match state", async () => {
    render(<AgentsListUI agents={agents} />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search agents" }), { target: { value: "zzz" } });
    // Shown in the table and announced by the list's live region.
    await waitFor(() => expect(screen.getByTestId("datalist-status")).toHaveTextContent("No agent name or instructions match this search."));
    expect(screen.getAllByText("No agent name or instructions match this search.")).toHaveLength(2);
    expect(screen.getByTestId("agents-count")).toHaveTextContent("0 of 3 agents");
  });
});

describe("AgentsListUI system agents", () => {
  const rows = [
    { id: "p", name: "Plain", latest_version: 1, builtin_role: null },
    { id: "a", name: "Architect", latest_version: 1, builtin: true, builtin_role: "architect" as const },
    { id: "d", name: "Architect drafter", latest_version: 1, builtin: true, builtin_role: "drafter" as const },
  ];

  it("marks built-in rows with a Built-in chip and drafters as a System helper", () => {
    render(<AgentsListUI agents={rows} />);
    const architect = screen.getByRole("link", { name: /Architect$/ }).closest("tr") as HTMLElement;
    expect(within(architect).getByText("Built-in")).toBeInTheDocument();
    expect(within(architect).queryByText("System helper")).toBeNull();
    const drafter = screen.getByRole("link", { name: /Architect drafter/ }).closest("tr") as HTMLElement;
    expect(within(drafter).getByText("Built-in")).toBeInTheDocument();
    expect(within(drafter).getByText("System helper")).toBeInTheDocument();
    const plain = screen.getByRole("link", { name: "Plain" }).closest("tr") as HTMLElement;
    expect(within(plain).queryByText("Built-in")).toBeNull();
  });

  it("shows a Show system agents toggle only when wired, and reports changes", () => {
    const { rerender } = render(<AgentsListUI agents={rows} />);
    expect(screen.queryByLabelText("Show system agents")).toBeNull();
    const onChange = vi.fn();
    rerender(<AgentsListUI agents={rows} showSystem={false} onShowSystemChange={onChange} />);
    const toggle = screen.getByLabelText("Show system agents") as HTMLInputElement;
    expect(toggle.checked).toBe(false);
    fireEvent.click(toggle);
    expect(onChange).toHaveBeenCalledWith(true);
  });
});

describe("AgentsListUI pinned Architect", () => {
  const rows = [
    { id: "z", name: "Zed", latest_version: 3, builtin_role: null },
    { id: "a", name: "Architect", latest_version: 1, builtin: true, builtin_role: "architect" as const },
    { id: "b", name: "Alpha", latest_version: 1, builtin_role: null },
    { id: "d", name: "Architect drafter", latest_version: 1, builtin: true, builtin_role: "drafter" as const },
  ];
  const names = () => screen.getAllByTestId("agent-row").map((row) => within(row).getAllByRole("link")[0]?.getAttribute("aria-label") ?? row.textContent ?? "");

  it("keeps the Architect first under each sort direction, with its Built-in badge", () => {
    render(<AgentsListUI agents={rows} showSystem />);
    for (const header of ["Name", "Version", "Tools"]) {
      const button = screen.getByRole("button", { name: new RegExp(`^${header}`) });
      for (let i = 0; i < 3; i++) {
        fireEvent.click(button);
        const rowsNow = screen.getAllByTestId("agent-row");
        expect(within(rowsNow[0]!).getByTestId("builtin-badge")).toHaveTextContent("Built-in");
        expect(rowsNow[0]!.textContent).toMatch(/^Architect(?! drafter)/);
        expect(rowsNow[1]!.textContent).toMatch(/^Architect drafter/);
      }
    }
  });

  it("puts drafters right after the Architect and sorts normal agents below", () => {
    render(<AgentsListUI agents={rows} showSystem />);
    const order = screen.getAllByTestId("agent-row").map((r) => r.textContent ?? "");
    ["Architect", "Architect drafter", "Alpha", "Zed"].forEach((name, k) => expect(order[k]!.startsWith(name)).toBe(true));
    expect(order[0]!.startsWith("Architect drafter")).toBe(false);
  });

  it("does not force the Architect in when the search excludes it", async () => {
    render(<AgentsListUI agents={rows} />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search agents" }), { target: { value: "zed" } });
    await waitFor(() => expect(screen.getAllByTestId("agent-row")).toHaveLength(1));
    expect(screen.queryByTestId("builtin-badge")).toBeNull();
  });

  it("pins only when the Architect is in the shown (archived) set", () => {
    render(<AgentsListUI agents={[rows[0]!, rows[2]!]} scope="archived" />);
    expect(screen.queryByTestId("builtin-badge")).toBeNull();
    expect(screen.getAllByTestId("agent-row")[0]).toHaveTextContent("Alpha");
  });

  it("pins in the compact grid too", async () => {
    window.localStorage.setItem("studio.agents.view", "compact");
    render(<AgentsListUI agents={rows} />);
    await waitFor(() => expect(screen.getAllByTestId("agent-card")[0]).toHaveTextContent("Architect"));
    window.localStorage.removeItem("studio.agents.view");
  });
});

describe("AgentsListUI published summary", () => {
  const draft = { ...spec("x"), model: { provider: "anthropic", name: "claude-sonnet-5-5" }, tools: ["a", "b"] };
  const summary = { version: 2, model: { provider: "litellm", name: "gemma4-mlx-bf16" }, tool_count: 1, spec_hash: "h" };

  it("shows the published model and tool count, and flags unpublished draft changes", () => {
    render(<AgentsListUI agents={[{ id: "1", name: "球棒", latest_version: 2, latest_spec_summary: summary, draft_dirty: true, draft_spec: draft }]} />);
    const row = screen.getByTestId("agent-row");
    expect(within(row).getByText("litellm:gemma4-mlx-bf16")).toBeInTheDocument();
    expect(within(row).queryByText("anthropic:claude-sonnet-5-5")).toBeNull();
    expect(within(row).getByText("v2")).toBeInTheDocument();
    expect(within(row).getByText("Unpublished draft")).toBeInTheDocument();
    expect(within(row).getByText("1")).toBeInTheDocument();
  });

  it("a draft-only agent shows the draft model with a draft tag and no badge", () => {
    render(<AgentsListUI agents={[{ id: "1", name: "A", latest_version: null, latest_spec_summary: null, draft_dirty: false, draft_spec: draft }]} />);
    const row = screen.getByTestId("agent-row");
    expect(within(row).getByText("anthropic:claude-sonnet-5-5")).toBeInTheDocument();
    expect(within(row).getByText("draft")).toBeInTheDocument();
    expect(within(row).queryByText("Unpublished draft")).toBeNull();
  });
});

describe("AgentsListUI Bots", () => {
  const rows = [
    { id: "n", name: "News", latest_version: 1, bot: { icon: "\u{1F4F0}", summary: "Reads the feeds" } },
    { id: "b", name: "Blank", latest_version: null, bot: {} },
    { id: "p", name: "Plain", latest_version: 1, bot: null },
  ];
  const botsOnly = () => screen.getByRole("checkbox", { name: "Bots only" });

  it("marks Bots with their icon and a chip", () => {
    render(<AgentsListUI agents={rows} />);
    expect(screen.getAllByTestId("bot-badge")).toHaveLength(2);
    expect(screen.getByRole("link", { name: "News" }).closest("tr")).toHaveTextContent("\u{1F4F0}");
  });

  it("filters to the Bots and back", async () => {
    render(<AgentsListUI agents={rows} />);
    fireEvent.click(botsOnly());
    await waitFor(() => expect(screen.queryByText("Plain")).not.toBeInTheDocument());
    expect(screen.getByText("News")).toBeInTheDocument();
    expect(screen.getByText("Blank")).toBeInTheDocument();
    expect(screen.getByTestId("agents-count")).toHaveTextContent("2 of 3 agents");
    fireEvent.click(botsOnly());
    expect(await screen.findByText("Plain")).toBeInTheDocument();
    expect(screen.getByTestId("agents-count")).toHaveTextContent("3 agents");
  });

  it("filters the compact view too, and says when there is no Bot", () => {
    render(<AgentsListUI agents={[rows[2]]} />);
    fireEvent.click(screen.getByRole("radio", { name: "Compact" }));
    fireEvent.click(botsOnly());
    expect(screen.queryByTestId("agent-card")).not.toBeInTheDocument();
    expect(screen.getByText("No Bots")).toBeInTheDocument();
  });
});
