// The Request context step's "Accept page context" toggle (spec.accept_client_context): off leaves
// the spec's JSON as it was, on adds the flag, and it works from the keyboard-accessible checkbox.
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
vi.mock("@/lib/tools", () => ({ listTools: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(() => Promise.resolve([])), listEmbeddingModels: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(), fetchModels: vi.fn() };
});

import type { AgentSpec } from "@/lib/api";
import { fetchModels, fetchProcessorCatalog, stepStatus } from "@/components/agents/specSections";
import { modelsFixture, processorCatalogFixture } from "@/components/agents/specSections.fixtures";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { AgentEditor } from "../AgentEditor";
import { ConfigPanel } from "@/components/agentPage/ConfigPanel";
import type { Agent } from "@/lib/api";

const PLAIN = {
  spec_version: 1,
  name: "Helper",
  instructions: "Help",
  model: { provider: "test", name: "echo" },
  tools: [],
  model_settings: { temperature: null, max_tokens: null },
} as unknown as AgentSpec;

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchModels).mockResolvedValue(modelsFixture);
  vi.mocked(fetchProcessorCatalog).mockResolvedValue(processorCatalogFixture);
});

function Host({ initial, onSubmit }: { initial: AgentSpec; onSubmit: (spec: AgentSpec) => Promise<void> }) {
  const [step, setStep] = React.useState("request-context");
  return <AgentEditor initialData={initial} onSubmit={onSubmit} submitLabel="Save draft" stepper={{ activeStep: step, onStepChange: setStep, layout: "nav" }} />;
}

function setup(initial: AgentSpec) {
  const saved: AgentSpec[] = [];
  const view = render(<Host initial={initial} onSubmit={async (spec) => void saved.push(spec)} />);
  return { ...view, saved };
}

const toggle = () => screen.getByRole("checkbox", { name: "Accept page context" });
const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await act(async () => undefined);
};

describe("Accept page context toggle", () => {
  it("is off for an agent without the flag, which saves the same JSON", async () => {
    const { saved } = setup(PLAIN);
    expect(toggle()).not.toBeChecked();
    expect(toggle()).toHaveAccessibleDescription(/AG-UI context entries that name no field/);
    await save();
    expect(JSON.stringify(saved[0])).toBe(JSON.stringify(PLAIN));
  });

  it("on adds accept_client_context and shows it in the step's status; off removes the key", async () => {
    const { saved } = setup(PLAIN);
    fireEvent.click(toggle());
    expect(toggle()).toBeChecked();
    const nav = screen.getByRole("navigation", { name: "Editor steps" });
    expect(within(nav).getByRole("button", { name: /^Request context/ })).toHaveTextContent("Page context");
    await save();
    expect((saved[0] as { accept_client_context?: boolean }).accept_client_context).toBe(true);
    fireEvent.click(toggle());
    await save();
    expect(JSON.stringify(saved[1])).toBe(JSON.stringify(PLAIN));
  });

  it("starts on for a stored spec with the flag and can be turned off", async () => {
    const { saved } = setup({ ...PLAIN, accept_client_context: true } as AgentSpec);
    expect(toggle()).toBeChecked();
    fireEvent.click(toggle());
    await save();
    expect("accept_client_context" in (saved[0] as object)).toBe(false);
  });

  it("the step status counts fields and names the flag", () => {
    const fields = [{ name: "page", type: "string" }];
    expect(stepStatus("request-context", PLAIN)?.text).toBe("None");
    expect(stepStatus("request-context", { ...PLAIN, context_fields: fields } as AgentSpec)?.text).toBe("1 field");
    expect(stepStatus("request-context", { ...PLAIN, accept_client_context: true } as AgentSpec)?.text).toBe("Page context");
    expect(
      stepStatus("request-context", { ...PLAIN, context_fields: fields, accept_client_context: true } as AgentSpec)?.text,
    ).toBe("1 field, page context");
  });

  it("the Config panel says when an agent accepts page context", () => {
    const agent = (spec: AgentSpec) => ({ id: "a1", name: "Helper", draft_spec: spec, latest_version: null }) as Agent;
    const { rerender } = render(<ConfigPanel agent={agent(PLAIN)} versions={[]} />);
    expect(screen.queryByTestId("config-client-context")).toBeNull();
    rerender(<ConfigPanel agent={agent({ ...PLAIN, accept_client_context: true } as AgentSpec)} versions={[]} />);
    expect(screen.getByTestId("config-client-context")).toHaveTextContent("Accepts page context");
  });

  it("has no accessibility violations", async () => {
    const { container } = setup(PLAIN);
    await screen.findByRole("checkbox", { name: "Accept page context" });
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
