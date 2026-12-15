import { afterEach, describe, expect, test, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import React from "react";
import type { ArchitectAgentSpec, ArchitectOptions, ArchitectToolOption } from "@/lib/architect";
import { ArchitectForm } from "./ArchitectForm";
import { OPTIONS } from "./architectFixtures";

afterEach(cleanup);

const tool = (id: string, title: string, category: ArchitectToolOption["category"], extra: Partial<ArchitectToolOption> = {}): ArchitectToolOption => ({
  id,
  title,
  category,
  usable_in: "both",
  summary: `${title} in one line.`,
  description: `${title}: the long model-facing description of this tool.`,
  requires_approval: false,
  ...extra,
});

/** Out of display order on purpose: the form orders the groups, not the server. */
const TOOLS: ArchitectToolOption[] = [
  tool("atproto.richtext", "Bluesky rich text", "integrations"),
  tool("clock.now", "Current time", "general"),
  tool("http.request", "HTTP request", "general", { requires_approval: true }),
  tool("json.query", "Query JSON", "general"),
  tool("html.extract", "Extract from HTML", "content"),
  tool("feed.parse", "Parse a feed", "content"),
  tool("text.check", "Check a text", "content", { summary: "Cleans a draft and checks it." }),
  tool("http.request_unsafe", "Internal HTTP request", "unsafe", { requires_approval: true }),
  tool("clock.sleep", "Sleep", "workflow"),
  tool("workflow.return", "Return a value", "workflow", { usable_in: "workflow" }),
  tool("workflow.history", "Recent runs of this workflow", "workflow", { usable_in: "workflow" }),
];

const SERVERS = [
  { id: "m1", name: "docs", tools: ["search", "open"] },
  { id: "m2", name: "crm", tools: ["lookup"] },
];

const options = (over: Partial<ArchitectOptions> = {}): ArchitectOptions => ({ ...OPTIONS, tools: TOOLS, mcp_servers: SERVERS, ...over });

function mount(spec: Partial<ArchitectAgentSpec> | null = null, over: Partial<ArchitectOptions> = {}) {
  const source = { spec: spec ? { name: "Helper", instructions: "Help.", ...spec } : null, version: null, agentRowId: null };
  render(<ArchitectForm options={options(over)} source={source} onSaved={vi.fn()} onReload={vi.fn()} />);
  return within(screen.getByRole("group", { name: "Tools" }));
}

const header = (area: ReturnType<typeof mount>, name: string) => area.getByRole("button", { name });
const box = (area: ReturnType<typeof mount>, name: string) => area.queryByRole("checkbox", { name });

describe("Architect form: tools", () => {
  test("tools are grouped, the general group first and the unsafe one last", () => {
    const area = mount();
    expect(area.getAllByTestId("architect-tool-group").map((group) => within(group).getByRole("heading").textContent)).toEqual([
      "General", "Web and content", "Integrations", "Workflow control", "Unsafe",
    ]);
  });

  test("only the general group starts open", () => {
    const area = mount();
    expect(header(area, "General")).toHaveAttribute("aria-expanded", "true");
    for (const name of ["Web and content", "Integrations", "Workflow control", "Unsafe"]) expect(header(area, name)).toHaveAttribute("aria-expanded", "false");
    expect(box(area, "Current time")).toBeInTheDocument();
    expect(box(area, "Bluesky rich text")).toBeNull(); // hidden from the accessibility tree
    fireEvent.click(header(area, "Integrations"));
    expect(box(area, "Bluesky rich text")).toBeInTheDocument();
  });

  test("a group with a selected tool starts open and counts it; unticking does not close it", () => {
    const area = mount({ tools: ["atproto.richtext"] });
    expect(header(area, "Integrations")).toHaveAttribute("aria-expanded", "true");
    const group = header(area, "Integrations").closest<HTMLElement>("[data-testid=architect-tool-group]")!;
    expect(group).toHaveTextContent("1 of 1 selected");
    fireEvent.click(box(area, "Bluesky rich text")!);
    expect(group).toHaveTextContent("0 of 1 selected");
    expect(header(area, "Integrations")).toHaveAttribute("aria-expanded", "true");
  });

  test("a row shows the summary; the full description only on demand", () => {
    const area = mount();
    expect(box(area, "Current time")).toHaveAccessibleDescription("Current time in one line.");
    expect(area.queryByText(/long model-facing description/)).toBeNull();
    fireEvent.click(area.getByRole("button", { name: "Details of Current time" }));
    expect(area.getByText(/Current time: the long model-facing description/)).toBeInTheDocument();
  });

  test("tools only a workflow step can use are not offered", () => {
    const area = mount({ tools: ["workflow.return"] });
    expect(area.queryByText("Return a value")).toBeNull();
    expect(area.queryByText("Recent runs of this workflow")).toBeNull();
    const group = header(area, "Workflow control").closest<HTMLElement>("[data-testid=architect-tool-group]")!;
    expect(group).toHaveTextContent("0 of 1 selected");
  });

  test("an unsafe tool is badged, and one that waits for a person says so", () => {
    const area = mount();
    fireEvent.click(header(area, "Unsafe"));
    const row = box(area, "Internal HTTP request")!.closest("li")!;
    expect(within(row).getByText("unsafe")).toBeInTheDocument();
    expect(within(row).getByTestId("architect-needs-approval")).toHaveTextContent("needs approval");
    expect(within(box(area, "Current time")!.closest("li")!).queryByText("unsafe")).toBeNull();
  });

  test("the filter searches title, summary and id, opening what matches and hiding the rest", () => {
    const area = mount();
    const filter = area.getByRole("searchbox", { name: "Filter tools" });
    for (const query of ["bluesky", "atproto.rich"]) {
      fireEvent.change(filter, { target: { value: query } });
      expect(box(area, "Bluesky rich text")).toBeInTheDocument();
      expect(box(area, "Current time")).toBeNull();
      expect(area.getAllByRole("heading")).toHaveLength(1);
    }
    fireEvent.change(filter, { target: { value: "cleans a draft" } });
    expect(box(area, "Check a text")).toBeInTheDocument();
    fireEvent.change(filter, { target: { value: "nothing-like-this" } });
    expect(area.getByRole("status")).toHaveTextContent("No tools match");
    fireEvent.change(filter, { target: { value: "" } });
    expect(header(area, "Integrations")).toHaveAttribute("aria-expanded", "false");
  });

  test("a short list has no filter", () => {
    const area = mount(null, { tools: TOOLS.slice(0, 3) });
    expect(area.queryByRole("searchbox")).toBeNull();
  });

  test("options without picker fields still list every tool as general", () => {
    const area = mount(null, { tools: [{ id: "http.get", title: "HTTP GET", description: "Fetch a URL. Then more.", requires_approval: false }] });
    expect(box(area, "HTTP GET")).toHaveAccessibleDescription("Fetch a URL.");
  });
});

describe("Architect form: MCP tools", () => {
  const mcp = () => within(screen.getByRole("group", { name: "MCP tools" }));

  test("one group per server, collapsed unless a tool of it is selected", () => {
    mount({ mcp_tools: [{ server: "crm", tool: "lookup" }] });
    expect(mcp().getByRole("button", { name: "docs" })).toHaveAttribute("aria-expanded", "false");
    expect(mcp().getByRole("button", { name: "crm" })).toHaveAttribute("aria-expanded", "true");
    expect(mcp().getByRole("checkbox", { name: "crm · lookup" })).toBeChecked();
    expect(mcp().queryByRole("checkbox", { name: "docs · search" })).toBeNull();
    fireEvent.click(mcp().getByRole("button", { name: "docs" }));
    fireEvent.click(mcp().getByRole("checkbox", { name: "docs · search" }));
    expect(mcp().getByRole("checkbox", { name: "docs · search" })).toBeChecked();
    expect(mcp().getAllByTestId("architect-tool-group")[0]).toHaveTextContent("1 of 2 selected");
  });
});

describe("Architect form: integration tools", () => {
  const bluesky = tool("atproto.richtext", "Format Bluesky post", "content", { integration: "Bluesky" });
  const ticket = tool("tickets.create", "Create ticket", "integrations");

  test("an integration tool is in the Integrations group under its service, whatever its category", () => {
    const area = mount(null, { tools: [bluesky, ticket, tool("feed.parse", "Parse a feed", "content")] });
    fireEvent.click(header(area, "Integrations"));
    const group = header(area, "Integrations").closest<HTMLElement>("[data-testid=architect-tool-group]")!;
    expect(within(group).getByRole("heading", { name: "Bluesky" })).toBeInTheDocument();
    expect(within(within(group).getByRole("list", { name: "Bluesky" })).getByRole("checkbox", { name: "Format Bluesky post" })).toBeInTheDocument();
    expect(group).toHaveTextContent("0 of 2 selected");
    expect(header(area, "Web and content").closest("[data-testid=architect-tool-group]")).toHaveTextContent("0 of 1 selected");
  });

  test("there is no Integrations group without an integration or integrations-category tool", () => {
    const area = mount(null, { tools: [tool("clock.now", "Current time", "general")] });
    expect(area.queryByRole("button", { name: "Integrations" })).toBeNull();
    expect(area.queryByRole("heading", { name: "Bluesky" })).toBeNull();
  });
});
