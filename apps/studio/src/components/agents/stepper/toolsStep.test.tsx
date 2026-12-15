// The Tools step: sections with counts and a tri-state select-all, one row per tool with its details behind a
// disclosure, MCP servers grouped, search, the selected bar, and the saved spec (unchanged shape).
import React from "react";
import "@testing-library/jest-dom";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/agents/a1/editor",
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({ id: "a1" }),
}));
vi.mock("@/lib/tools", () => ({ listTools: vi.fn() }));
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(), listEmbeddingModels: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/mcpServers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/mcpServers")>();
  return { ...actual, mcpServers: { ...actual.mcpServers, list: vi.fn(), test: vi.fn() } };
});
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(), fetchModels: vi.fn() };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, agents: { ...actual.api.agents, list: vi.fn() } } };
});
vi.mock("@/lib/workflows", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/workflows")>();
  return { ...actual, listWorkflows: vi.fn() };
});

import { api, type Agent, type AgentSpec } from "@/lib/api";
import { listTools, type ToolDefinition } from "@/lib/tools";
import { listKnowledgeBases, type KnowledgeBase } from "@/lib/knowledge";
import { mcpServers, type McpServer } from "@/lib/mcpServers";
import { listWorkflows, type Workflow } from "@/lib/workflows";
import { fetchModels, fetchProcessorCatalog } from "@/components/agents/specSections";
import { modelsFixture, processorCatalogFixture } from "@/components/agents/specSections.fixtures";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { AgentEditor } from "../AgentEditor";

const RESEARCH = "11111111-1111-4111-8111-111111111111";
const REFUND = "22222222-2222-4222-8222-222222222222";
const DOCS_KB = "33333333-3333-4333-8333-333333333333";

const tool = (id: string, title: string, summary: string, extra: Partial<ToolDefinition> = {}): ToolDefinition => ({
  id,
  title,
  summary,
  description: `${summary} Long model-facing text with \`max_items\`.`,
  side_effect: false,
  external_idempotent: false,
  input_schema: {},
  allowed: true,
  ...extra,
});
const TOOLS = [
  tool("clock.now", "Current time", "Reads the current UTC time."),
  tool("http.request", "HTTP request", "Sends one HTTPS request.", { side_effect: true }),
  tool("secrets.request", "Request a secret", "Asks a person for a credential.", { side_effect: true }),
  tool("tickets.create", "Create ticket", "Creates a ticket.", { side_effect: true, allowed: false }),
];

const server = (name: string, extra: Partial<McpServer> = {}): McpServer => ({
  id: `srv-${name}`, name, url: "https://mcp.example.com/mcp", transport: "streamable_http", enabled: true, header_names: [],
  created_at: null, updated_at: null, last_checked_at: null, last_status: null, last_error_code: null, ...extra,
});
const mcpTool = (name: string, annotations?: Record<string, boolean>) => ({
  name, description: `${name} description. Second sentence.`, summary: `${name} description.`, input_schema: {}, ...(annotations ? { annotations } : {}),
});
const BROWSER = Array.from({ length: 10 }, (_, i) => mcpTool(`browser_${i}`));

const KBS = [{ id: DOCS_KB, name: "Product docs", description: "Manuals. And more.", document_count: 2 }] as unknown as KnowledgeBase[];
const AGENTS = [
  { id: RESEARCH, name: "Research Helper", draft_spec: { instructions: "Find sources. Cite them.", approvals: { tools: ["x"] } }, latest_version: 3, archived: false },
] as unknown as Agent[];
const WORKFLOWS = [
  {
    id: REFUND, name: "Refund Request", latest_version: 2, archived: false,
    draft_spec: { description: "Refunds an order. Needs a manager.", steps: [{ id: "ok", type: "approval" }, { id: "wait", type: "sleep" }] },
  },
] as unknown as Workflow[];

const PLAIN = {
  spec_version: 1,
  name: "Boss",
  instructions: "Delegate",
  model: { provider: "test", name: "echo" },
  tools: [],
  model_settings: { temperature: null, max_tokens: null },
} as unknown as AgentSpec;

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listTools).mockResolvedValue(TOOLS);
  vi.mocked(listKnowledgeBases).mockResolvedValue(KBS);
  vi.mocked(api.agents.list).mockResolvedValue(AGENTS);
  vi.mocked(listWorkflows).mockResolvedValue(WORKFLOWS);
  vi.mocked(mcpServers.list).mockResolvedValue([server("docs"), server("playwright")]);
  vi.mocked(mcpServers.test).mockImplementation(async (id: string) => ({
    status: "ok",
    tools: id === "srv-docs" ? [mcpTool("search", { readOnlyHint: true }), mcpTool("publish", { destructiveHint: true })] : BROWSER,
  }));
  vi.mocked(fetchModels).mockResolvedValue(modelsFixture);
  vi.mocked(fetchProcessorCatalog).mockResolvedValue(processorCatalogFixture);
});

function Host({ initial, onSubmit }: { initial: AgentSpec; onSubmit: (spec: AgentSpec) => Promise<void> }) {
  const [step, setStep] = React.useState("tools");
  return <AgentEditor initialData={initial} onSubmit={onSubmit} submitLabel="Save draft" stepper={{ activeStep: step, onStepChange: setStep, layout: "nav" }} />;
}

async function setup(initial: AgentSpec = PLAIN) {
  const saved: Record<string, unknown>[] = [];
  const view = render(
    <Host
      initial={initial}
      onSubmit={async (spec) => {
        saved.push(spec as unknown as Record<string, unknown>);
      }}
    />,
  );
  await act(async () => undefined);
  return { ...view, saved };
}

const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await act(async () => undefined);
};
const section = (name: string) => screen.getByRole("region", { name });
const box = (name: string | RegExp) => screen.getByRole("checkbox", { name }) as HTMLInputElement;
const click = async (element: HTMLElement) => {
  fireEvent.click(element);
  await act(async () => undefined);
};
const serverGroup = (name: string) => document.querySelector(`[data-testid="mcp-picker-server"][data-server-name="${name}"]`) as HTMLElement;
const loadTools = (name: string) => click(within(serverGroup(name)).getByRole("button", { name: /Load tools/ }));
const count = (name: string) => within(section(name)).getAllByTestId("section-count")[0];
const search = (value: string) => fireEvent.change(screen.getByRole("searchbox", { name: "Search tools" }), { target: { value } });
const chips = () => screen.queryAllByTestId("selected-chip").map((chip) => chip.getAttribute("data-chip"));

describe("Tools step sections", () => {
  it("groups the tools into five collapsible sections, each with selected / total", async () => {
    await setup({ ...PLAIN, tools: ["clock.now"] } as unknown as AgentSpec);
    for (const name of ["Built-in tools", "MCP servers", "Knowledge bases", "Agents as tools", "Workflows as tools"]) {
      expect(within(section(name)).getByRole("button", { name })).toHaveAttribute("aria-expanded", "true");
    }
    expect(count("Built-in tools")).toHaveTextContent("1 / 4 selected");
    expect(count("Knowledge bases")).toHaveTextContent("0 / 1 selected");
    expect(count("Agents as tools")).toHaveTextContent("0 / 1 selected");
    expect(count("Workflows as tools")).toHaveTextContent("0 / 1 selected");

    const header = within(section("Built-in tools")).getByRole("button", { name: "Built-in tools" });
    fireEvent.click(header);
    expect(header).toHaveAttribute("aria-expanded", "false");
    expect(document.getElementById(header.getAttribute("aria-controls")!)).not.toBeVisible();
    expect(count("Built-in tools")).toHaveTextContent("1 / 4 selected");
  });

  it("selects all, none and shows mixed in between; a disallowed tool is left alone", async () => {
    const { saved } = await setup({ ...PLAIN, tools: ["http.request"] } as unknown as AgentSpec);
    const all = () => box("Select all built-in tools");
    expect(all()).toHaveAttribute("aria-checked", "mixed");
    expect(all().indeterminate).toBe(true);
    await click(all());
    expect(all()).toBeChecked();
    expect(all()).not.toHaveAttribute("aria-checked");
    expect(all().indeterminate).toBe(false);
    await save();
    expect(saved[0].tools).toEqual(["http.request", "clock.now", "secrets.request"]);
    await click(all());
    expect(all()).not.toBeChecked();
    await save();
    expect(saved[1].tools).toEqual([]);
  });

  it("clearing a section drops the approvals of its tools", async () => {
    const { saved } = await setup({ ...PLAIN, tools: ["http.request"], approvals: { tools: ["http.request"] } } as unknown as AgentSpec);
    await click(box("Select all built-in tools")); // mixed: selects the rest
    await click(box("Select all built-in tools"));
    await save();
    expect(saved[0]).not.toHaveProperty("approvals");
  });

  it("operations.propose asks a person and is not read-only, though it declares no side effect", async () => {
    // The call writes only a proposal, but an approved card changes the platform.
    vi.mocked(listTools).mockResolvedValue([
      ...TOOLS,
      tool("operations.propose", "Propose an operation", "Proposes a change to the platform as a card."),
    ]);
    await setup({ ...PLAIN, tools: ["operations.propose"] } as unknown as AgentSpec);
    const row = (id: string) => within(document.querySelector(`[data-tool-id="${id}"]`) as HTMLElement);
    expect(row("operations.propose").getByText("needs approval")).toBeInTheDocument();
    expect(row("operations.propose").queryByText("read-only")).toBeNull();
    expect(row("clock.now").getByText("read-only")).toBeInTheDocument(); // a genuinely read-only tool still is
  });

  it("one row per tool: name, one-line summary and risk badges; the full description only behind Details", async () => {
    await setup({ ...PLAIN, tools: ["clock.now"], approvals: { tools: ["clock.now"] } } as unknown as AgentSpec);
    const row = (id: string) => within(document.querySelector(`[data-tool-id="${id}"]`) as HTMLElement);
    expect(row("clock.now").getByText("Reads the current UTC time.")).toBeInTheDocument();
    expect(row("clock.now").getByText("read-only")).toBeInTheDocument();
    expect(row("clock.now").getByText("needs approval")).toBeInTheDocument();
    expect(row("http.request").getByText("sends data out")).toBeInTheDocument();
    expect(row("http.request").queryByText("read-only")).toBeNull();
    expect(row("http.request").queryByText("needs approval")).toBeNull();
    expect(row("secrets.request").getByText("needs approval")).toBeInTheDocument(); // always asks a person
    expect(row("tickets.create").getByText("Disabled by platform policy")).toBeInTheDocument();
    expect(box("Create ticket (tickets.create)")).toBeDisabled();

    expect(screen.queryByText(/Long model-facing text/)).toBeNull();
    const details = row("http.request").getByRole("button", { name: "Details of HTTP request" });
    expect(details).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    const panel = document.getElementById(details.getAttribute("aria-controls")!)!;
    expect(panel).toHaveTextContent("Long model-facing text with max_items.");
    expect(within(panel).getByText("max_items").tagName).toBe("CODE");
    expect(panel.querySelectorAll("p").length).toBe(2); // a line per sentence
    fireEvent.click(details);
    expect(screen.queryByText(/Long model-facing text/)).toBeNull();
  });
});

describe("Tools step: MCP servers", () => {
  it("groups tools per server with a tri-state server box; a large server starts collapsed", async () => {
    const { saved } = await setup();
    await loadTools("docs");
    await loadTools("playwright");
    const docs = within(serverGroup("docs"));
    expect(docs.getByRole("button", { name: "docs" })).toHaveAttribute("aria-expanded", "true");
    expect(docs.getByText("read-only")).toBeInTheDocument();
    expect(docs.getByText("sends data out")).toBeInTheDocument();
    const browser = within(serverGroup("playwright")).getByRole("button", { name: "playwright" });
    expect(browser).toHaveAttribute("aria-expanded", "false");
    expect(serverGroup("playwright")).toHaveTextContent("0 of 10 selected");
    expect(count("MCP servers")).toHaveTextContent("0 / 12 selected");

    await click(box("docs/search"));
    expect(box("Select all tools of docs")).toHaveAttribute("aria-checked", "mixed");
    expect(box("Select all MCP tools")).toHaveAttribute("aria-checked", "mixed");
    await click(box("Select all tools of docs"));
    expect(box("Select all tools of docs")).toBeChecked();
    expect(serverGroup("docs")).toHaveTextContent("2 of 2 selected");
    await save();
    expect(saved[0].mcp_tools).toEqual([{ server: "docs", tool: "search" }, { server: "docs", tool: "publish" }]);
    await click(box("Select all tools of docs"));
    await save();
    expect(saved[1]).not.toHaveProperty("mcp_tools");
  });

  it("each tool describes itself on focus and in its details", async () => {
    await setup();
    await loadTools("docs");
    expect(box("docs/search")).toHaveAccessibleDescription("search description.");
    fireEvent.click(screen.getByRole("button", { name: "Details of docs/search" }));
    expect(screen.getByText("Second sentence.")).toBeInTheDocument();
  });

  it("claims nothing for a tool whose hints do not say", async () => {
    vi.mocked(mcpServers.test).mockResolvedValue({ status: "ok", tools: [mcpTool("plain"), mcpTool("vague", {}), mcpTool("web", { readOnlyHint: true, openWorldHint: true })] });
    await setup();
    await loadTools("docs");
    const cell = (name: string) => within(box(name).closest("li") as HTMLElement);
    for (const name of ["docs/plain", "docs/vague"]) {
      expect(cell(name).queryByText("read-only")).toBeNull();
      expect(cell(name).queryByText("sends data out")).toBeNull();
      await click(box(name));
    }
    expect(screen.getByTestId("selected-risks")).toHaveTextContent("0 need approval · 0 send data out");
    expect(cell("docs/web").getByText("read-only")).toBeInTheDocument();
    expect(cell("docs/web").getByText("sends data out")).toBeInTheDocument();
    await click(box("docs/web"));
    expect(screen.getByTestId("selected-risks")).toHaveTextContent("1 sends data out");
  });

  it("shows selected tools of a server before its tools are loaded, and of an unregistered server", async () => {
    await setup({ ...PLAIN, mcp_tools: [{ server: "docs", tool: "search" }, { server: "ghost", tool: "lookup" }] } as unknown as AgentSpec);
    expect(box("docs/search")).toBeChecked();
    expect(serverGroup("ghost")).toHaveTextContent("server not registered");
    expect(within(serverGroup("ghost")).queryByRole("button", { name: /Load tools/ })).toBeNull();
    await click(box("ghost/lookup"));
    expect(serverGroup("ghost")).toBeNull();
  });
});

describe("Tools step: agents, workflows and knowledge bases", () => {
  it("shows name, one line and what is known to wait or run long", async () => {
    await setup();
    const row = (name: string) => within(box(name).closest("li") as HTMLElement);
    expect(row("Use workflow Refund Request as a tool").getByText("Refunds an order.")).toBeInTheDocument();
    expect(row("Use workflow Refund Request as a tool").getByText("may wait for a person")).toBeInTheDocument();
    expect(row("Use workflow Refund Request as a tool").getByText("long-running")).toBeInTheDocument();
    expect(row("Use agent Research Helper as a tool").getByText("Find sources.")).toBeInTheDocument();
    expect(row("Use agent Research Helper as a tool").getByText("may wait for a person")).toBeInTheDocument();
    expect(row("Attach knowledge base Product docs").getByText("Manuals.")).toBeInTheDocument();
  });
});

describe("Tools step search", () => {
  it("filters every section by name and summary, expands matches and says when nothing matches", async () => {
    await setup();
    await loadTools("playwright");
    fireEvent.click(within(section("Built-in tools")).getByRole("button", { name: "Built-in tools" })); // collapsed
    search("https request");
    expect(within(section("Built-in tools")).getByRole("button", { name: "Built-in tools" })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("checkbox", { name: "HTTP request (http.request)" })).toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: "Current time (clock.now)" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Knowledge bases" })).toBeNull();
    expect(screen.queryByRole("region", { name: "MCP servers" })).toBeNull();

    search("browser_3");
    expect(within(serverGroup("playwright")).getByRole("button", { name: "playwright" })).toHaveAttribute("aria-expanded", "true");
    expect(box("playwright/browser_3")).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: "playwright/browser_4" })).toBeNull();

    search("manuals");
    expect(box("Attach knowledge base Product docs")).toBeVisible();

    search("zzz");
    expect(screen.getByTestId("tool-search-empty")).toHaveTextContent("No tools match “zzz”.");
    expect(screen.queryByRole("region", { name: "Built-in tools" })).toBeNull();
    search("");
    expect(screen.queryByTestId("tool-search-empty")).toBeNull();
    expect(section("Built-in tools")).toBeVisible();
  });

  it("select-all while searching acts only on what is shown", async () => {
    const { saved } = await setup();
    search("clock");
    await click(box("Select all matching built-in tools"));
    await save();
    expect(saved[0].tools).toEqual(["clock.now"]);
  });
});

describe("Tools step selected bar", () => {
  it("is empty until something is selected, then shows chips (one per MCP server) and risk counts", async () => {
    const { saved } = await setup();
    expect(screen.getByTestId("selected-bar")).toHaveTextContent("Nothing selected yet.");
    await loadTools("docs");
    await click(box("HTTP request (http.request)"));
    await click(box("Current time (clock.now)"));
    await click(box("Select all tools of docs"));
    await click(box("Attach knowledge base Product docs"));
    await click(box("Use agent Research Helper as a tool"));
    await click(box("Use workflow Refund Request as a tool"));
    await click(screen.getByLabelText("Require approval for docs/publish"));
    expect(chips()).toEqual(["builtin:http.request", "builtin:clock.now", "mcp:docs", `knowledge:${DOCS_KB}`, `agent:${RESEARCH}`, `workflow:${REFUND}`]);
    const bar = within(screen.getByTestId("selected-bar"));
    expect(bar.getByText("docs · 2 tools")).toBeInTheDocument();
    expect(screen.getByTestId("selected-risks")).toHaveTextContent("1 needs approval · 2 send data out");

    for (const name of ["Remove HTTP request", "Remove all tools of docs", "Remove knowledge base Product docs", "Remove agent tool Research Helper", "Remove workflow tool Refund Request"]) {
      await click(bar.getByRole("button", { name: `${name} from the selection` }));
    }
    expect(chips()).toEqual(["builtin:clock.now"]);
    await save();
    expect(saved[0]).toEqual({ ...PLAIN, tools: ["clock.now"] });
  });
});

describe("Tools step spec", () => {
  it("saves the same spec as the flat lists did for the same selections", async () => {
    const { saved } = await setup();
    await loadTools("docs");
    await click(box("HTTP request (http.request)"));
    await click(box("Current time (clock.now)"));
    await click(box("docs/publish"));
    await click(box("docs/search"));
    await click(box("Attach knowledge base Product docs"));
    await click(box("Use agent Research Helper as a tool"));
    await click(box("Use workflow Refund Request as a tool"));
    await save();
    // Literally what the previous step wrote: ids in click order, refs in their default shapes, no other key.
    expect(saved[0]).toEqual({
      ...PLAIN,
      tools: ["http.request", "clock.now"],
      mcp_tools: [{ server: "docs", tool: "publish" }, { server: "docs", tool: "search" }],
      knowledge_bases: [{ id: DOCS_KB, top_k: 8 }],
      agent_tools: [{ agent_id: RESEARCH }],
      workflow_tools: [{ workflow_id: REFUND }],
    });
  });

  it("unticking everything again restores the original JSON", async () => {
    const { saved } = await setup();
    for (const name of ["Attach knowledge base Product docs", "Use agent Research Helper as a tool", "Use workflow Refund Request as a tool"]) {
      await click(box(name));
      await click(box(name));
    }
    await save();
    expect(JSON.stringify(saved[0])).toBe(JSON.stringify(PLAIN));
  });

  it("an untouched stored spec saves byte-identical JSON, unknown entries included", async () => {
    const stored = {
      ...PLAIN,
      tools: ["retired.tool", "clock.now"],
      mcp_tools: [{ server: "ghost", tool: "lookup" }],
      knowledge_bases: [{ id: DOCS_KB, top_k: 3 }],
      approvals: { tools: ["clock.now"] },
      agent_tools: [{ agent_id: RESEARCH, version: 2 }],
      workflow_tools: [{ workflow_id: REFUND, mode: "background" }],
    } as unknown as AgentSpec;
    const { saved } = await setup(stored);
    // A tool the catalogue no longer has is listed, so it can be removed.
    expect(box("retired.tool (retired.tool)")).toBeChecked();
    await save();
    expect(JSON.stringify(saved[0])).toBe(JSON.stringify(stored));
  });

  it("has no axe violations with a selection, a loaded server and open details", async () => {
    const { container } = await setup({ ...PLAIN, tools: ["http.request"], agent_tools: [{ agent_id: RESEARCH }] } as unknown as AgentSpec);
    await loadTools("docs");
    await click(box("docs/search"));
    fireEvent.click(screen.getByRole("button", { name: "Details of HTTP request" }));
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});

describe("Tools step: integration tools", () => {
  const BLUESKY = tool("atproto.richtext", "Format Bluesky post: hashtags and links", "Formats rich text for a Bluesky post.", { integration: "Bluesky" });
  const withIntegration = (extra: Partial<ToolDefinition> = {}) => vi.mocked(listTools).mockResolvedValue([...TOOLS, { ...BLUESKY, ...extra }]);
  const rows = (name: string) => within(section(name)).getAllByRole("checkbox").filter((c) => c.closest("li")).map((c) => c.getAttribute("aria-label"));

  it("lists them in their own section under the service, not among the built-in tools", async () => {
    withIntegration();
    const view = await setup();
    expect(rows("Integrations")).toEqual(["Format Bluesky post: hashtags and links (atproto.richtext)"]);
    expect(within(section("Integrations")).getByRole("heading", { name: "Bluesky" })).toBeInTheDocument();
    expect(rows("Built-in tools")).not.toContain("Format Bluesky post: hashtags and links (atproto.richtext)");
    expect(count("Built-in tools")).toHaveTextContent("0 / 4 selected");
    expect(count("Integrations")).toHaveTextContent("0 / 1 selected");
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);

  it("selects each section on its own", async () => {
    withIntegration();
    await setup();
    await click(box("Select all built-in tools"));
    expect(count("Built-in tools")).toHaveTextContent("3 / 4 selected");
    expect(count("Integrations")).toHaveTextContent("0 / 1 selected");
    await click(box("Select all integration tools"));
    expect(count("Integrations")).toHaveTextContent("1 / 1 selected");
    expect(count("Built-in tools")).toHaveTextContent("3 / 4 selected");
  });

  it("shows, removes and saves a tool an agent already uses", async () => {
    withIntegration();
    const { saved } = await setup({ ...PLAIN, tools: ["atproto.richtext", "clock.now"] } as unknown as AgentSpec);
    expect(box(/Format Bluesky post/).checked).toBe(true);
    expect(count("Integrations")).toHaveTextContent("1 / 1 selected");
    expect(count("Built-in tools")).toHaveTextContent("1 / 4 selected");
    await save();
    expect(saved[0].tools).toEqual(["atproto.richtext", "clock.now"]);
    await click(screen.getByRole("button", { name: "Remove Format Bluesky post: hashtags and links from the selection" }));
    expect(box(/Format Bluesky post/).checked).toBe(false);
    await save();
    expect(saved[1].tools).toEqual(["clock.now"]);
  });

  it("finds them by service, id and words of the summary", async () => {
    withIntegration();
    await setup();
    for (const query of ["bluesky", "atproto", "rich text"]) {
      search(query);
      expect(box(/Format Bluesky post/)).toBeVisible();
      expect(screen.queryByTestId("tool-search-empty")).not.toBeInTheDocument();
    }
    search("current time");
    expect(screen.queryByRole("region", { name: "Integrations" })).not.toBeInTheDocument();
  });

  it("has no section when there is no integration tool, or none allowed and none selected", async () => {
    const { unmount } = await setup();
    expect(screen.queryByRole("region", { name: "Integrations" })).not.toBeInTheDocument();
    unmount();
    withIntegration({ allowed: false });
    await setup();
    expect(screen.queryByRole("region", { name: "Integrations" })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: /Format Bluesky post/ })).not.toBeInTheDocument();
  });

  it("keeps a selected tool that is no longer allowed", async () => {
    withIntegration({ allowed: false });
    await setup({ ...PLAIN, tools: ["atproto.richtext"] } as unknown as AgentSpec);
    expect(box(/Format Bluesky post/).checked).toBe(true);
  });
});
