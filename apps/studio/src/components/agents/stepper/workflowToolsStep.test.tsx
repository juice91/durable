// Workflows as tools: the Tools step's "Workflows as tools" section: add a published workflow, edit its settings,
// round trip, inline and server errors, the nav status.
import React from "react";
import "@testing-library/jest-dom";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/agents/a1/editor",
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({ id: "a1" }),
}));
vi.mock("@/lib/tools", () => ({ listTools: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(() => Promise.resolve([])), listEmbeddingModels: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/mcpServers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/mcpServers")>();
  return { ...actual, mcpServers: { ...actual.mcpServers, list: vi.fn(() => Promise.resolve([])), test: vi.fn() } };
});
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(), fetchModels: vi.fn() };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, agents: { ...actual.api.agents, list: vi.fn(() => Promise.resolve([])) } } };
});
vi.mock("@/lib/workflows", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/workflows")>();
  return { ...actual, listWorkflows: vi.fn() };
});

import type { AgentSpec } from "@/lib/api";
import { listWorkflows, type Workflow } from "@/lib/workflows";
import { fetchModels, fetchProcessorCatalog, stepForErrorMessage } from "@/components/agents/specSections";
import { modelsFixture, processorCatalogFixture } from "@/components/agents/specSections.fixtures";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { chooseValue } from "@/test/select";
import { AgentEditor } from "../AgentEditor";
import { defaultWorkflowToolName, workflowToolProblems } from "../workflowTools";

const REFUND = "11111111-1111-4111-8111-111111111111";
const NIGHTLY = "22222222-2222-4222-8222-222222222222";
const DRAFT_ONLY = "33333333-3333-4333-8333-333333333333";

const workflow = (id: string, name: string, extra: Partial<Workflow> = {}) =>
  ({ id, name, draft_spec: null, latest_version: 3, archived: false, ...extra }) as Workflow;
const WORKFLOWS = [workflow(REFUND, "Refund Request"), workflow(NIGHTLY, "Nightly", { latest_version: 1 }), workflow(DRAFT_ONLY, "Draft only", { latest_version: null })];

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
  vi.mocked(listWorkflows).mockResolvedValue(WORKFLOWS);
  vi.mocked(fetchModels).mockResolvedValue(modelsFixture);
  vi.mocked(fetchProcessorCatalog).mockResolvedValue(processorCatalogFixture);
});

function Host({ initial, onSubmit, serverError = null }: { initial: AgentSpec; onSubmit: (spec: AgentSpec) => Promise<void>; serverError?: string | null }) {
  const [step, setStep] = React.useState("tools");
  return <AgentEditor initialData={initial} onSubmit={onSubmit} submitLabel="Save draft" serverError={serverError} stepper={{ activeStep: step, onStepChange: setStep, layout: "nav" }} />;
}

function setup(initial: AgentSpec, props: Partial<React.ComponentProps<typeof Host>> = {}) {
  const saved: AgentSpec[] = [];
  const onSubmit = vi.fn(async (spec: AgentSpec) => {
    saved.push(spec);
  });
  const view = render(<Host initial={initial} onSubmit={onSubmit} {...props} />);
  return { ...view, saved, onSubmit };
}

const navButton = (label: RegExp) => within(screen.getByRole("navigation", { name: "Editor steps" })).getByRole("button", { name: label });
const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await act(async () => undefined);
};
const toolsOf = (spec: AgentSpec) => (spec as unknown as { workflow_tools?: unknown[] }).workflow_tools;

async function addWorkflow(name: string) {
  fireEvent.click(await screen.findByRole("checkbox", { name: `Use workflow ${name} as a tool` }));
}

describe("Workflows as tools section of the Tools step", () => {
  it("an agent without refs saves the same JSON, with no workflow_tools key", async () => {
    const { saved } = setup(PLAIN);
    await screen.findByTestId("workflow-tools-count");
    await save();
    expect(JSON.stringify(saved[0])).toBe(JSON.stringify(PLAIN));
  });

  it("offers only published workflows, adds one in the default shape and removing it restores the JSON", async () => {
    const { saved } = setup(PLAIN);
    await screen.findByRole("checkbox", { name: "Use workflow Refund Request as a tool" });
    expect(screen.queryByRole("checkbox", { name: "Use workflow Draft only as a tool" })).toBeNull();
    await addWorkflow("Refund Request");

    expect(navButton(/^Tools/)).toHaveTextContent("1 tool");
    expect(screen.getByTestId("workflow-tools-count")).toHaveTextContent("1 added (max 8)");
    expect(screen.getByLabelText("Tool name")).toHaveAttribute("placeholder", "refund_request");
    await save();
    expect(toolsOf(saved[0])).toEqual([{ workflow_id: REFUND }]);

    fireEvent.click(screen.getByRole("button", { name: "Remove Refund Request" }));
    await save();
    expect(JSON.stringify(saved[1])).toBe(JSON.stringify(PLAIN));
  });

  it("background mode hides the timeout and is stored; waiting is the default and left out", async () => {
    const { saved } = setup(PLAIN);
    await addWorkflow("Nightly");
    expect(screen.getByLabelText("Timeout in seconds (1–86400)")).toBeInTheDocument();
    chooseValue(screen.getByRole("combobox", { name: "When called" }), "background");
    expect(screen.queryByLabelText("Timeout in seconds (1–86400)")).not.toBeInTheDocument();
    await save();
    expect(toolsOf(saved[0])).toEqual([{ workflow_id: NIGHTLY, mode: "background" }]);
    chooseValue(screen.getByRole("combobox", { name: "When called" }), "wait");
    await save();
    expect(toolsOf(saved[1])).toEqual([{ workflow_id: NIGHTLY }]);
  });

  it("flags a bad name in the nav status", async () => {
    setup(PLAIN);
    await addWorkflow("Nightly");
    fireEvent.change(screen.getByLabelText("Tool name"), { target: { value: "Bad Name" } });
    await waitFor(() => expect(navButton(/^Tools/)).toHaveTextContent("1 problem"));
  });

  it("shows a publish refusal on the Tools step", async () => {
    setup(PLAIN, { serverError: "workflow tool: workflow 'Nightly' has no published version" });
    await act(async () => undefined);
    expect(navButton(/^Tools/)).toHaveAttribute("aria-current", "step");
    expect(stepForErrorMessage("duplicate workflow tool: x")).toBe("tools");
  });

  it("lists problems the API would refuse", () => {
    const spec = { ...PLAIN, workflow_tools: [{ workflow_id: "x" }, { workflow_id: REFUND, timeout_seconds: 0 }, { workflow_id: REFUND }] } as unknown as AgentSpec;
    expect(workflowToolProblems(spec).map((p) => p.field)).toEqual(["0-workflow_id", "1-timeout_seconds", "2-workflow_id"]);
    expect(defaultWorkflowToolName("123 go!", REFUND)).toBe("workflow_123_go");
    expect(defaultWorkflowToolName("", REFUND)).toBe("workflow_11111111");
  });

  it("has no accessibility violations with a ref", async () => {
    const { container } = setup({ ...PLAIN, workflow_tools: [{ workflow_id: REFUND }] } as unknown as AgentSpec);
    await screen.findByRole("heading", { name: "Refund Request" });
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
