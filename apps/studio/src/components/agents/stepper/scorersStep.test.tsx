// The Scorers step: attached scorers and suggested rules inside the editor, outside the draft.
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
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(() => Promise.resolve([])), listEmbeddingModels: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/tools", () => ({ listTools: vi.fn(() => Promise.resolve([])) }));
vi.mock("@/lib/mcpServers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/mcpServers")>();
  return { ...actual, mcpServers: { ...actual.mcpServers, list: vi.fn(() => Promise.resolve([])), test: vi.fn() } };
});
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(), fetchModels: vi.fn() };
});
vi.mock("@/lib/scorers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/scorers")>();
  return { ...actual, listAgentScorers: vi.fn(), listReusableScorers: vi.fn(), attachScorer: vi.fn(), detachScorer: vi.fn() };
});

import type { AgentSpec } from "@/lib/api";
import { attachScorer, listAgentScorers, listReusableScorers, type AttachedScorer, type ReusableScorer } from "@/lib/scorers";
import { fetchModels, fetchProcessorCatalog } from "@/components/agents/specSections";
import { modelsFixture, processorCatalogFixture } from "@/components/agents/specSections.fixtures";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { optionsOf } from "@/test/select";
import { AgentEditor } from "../AgentEditor";
import type { EditorLayout } from "./editorFit";
import { EDITOR_STEPS } from "./registry";

const PLAIN = { spec_version: 1, name: "Support bot", instructions: "Help people", model: { provider: "test", name: "echo" }, tools: [] } as unknown as AgentSpec;
const evaluator = { kind: "contains", value: "hello" } as const;
const attached: AttachedScorer = { id: "s1", name: "polite", description: null, evaluator, sampling_rate: 0.5 } as AttachedScorer;
const reusable = { id: "s2", name: "short", description: null, evaluator } as ReusableScorer;

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(fetchModels).mockResolvedValue(modelsFixture);
  vi.mocked(fetchProcessorCatalog).mockResolvedValue(processorCatalogFixture);
  vi.mocked(listAgentScorers).mockResolvedValue([attached]);
  vi.mocked(listReusableScorers).mockResolvedValue([attached as unknown as ReusableScorer, reusable]);
});

function Host({ agentId = "a1", readOnly = false, layout = "nav", start = "scorers", onDirtyChange, onSubmit = async () => undefined }: {
  agentId?: string;
  readOnly?: boolean;
  layout?: EditorLayout;
  start?: string;
  onDirtyChange?: (dirty: boolean) => void;
  onSubmit?: (spec: AgentSpec) => Promise<void>;
}) {
  const [step, setStep] = React.useState(start);
  return (
    <AgentEditor agentId={agentId || undefined} readOnly={readOnly} initialData={PLAIN} onSubmit={onSubmit} onDirtyChange={onDirtyChange} submitLabel="Save draft" stepper={{ activeStep: step, onStepChange: setStep, layout }} />
  );
}

const region = () => screen.getByRole("region", { name: "Scorers" });

describe("Scorers step", () => {
  it("comes right after Tools", () => {
    const ids = EDITOR_STEPS.map((step) => step.id);
    expect(ids[ids.indexOf("tools") + 1]).toBe("scorers");
  });

  it("shows the note, the attached scorers and the suggestions in the step's own frame", async () => {
    render(<Host />);
    const step = region();
    expect(step).toBeVisible();
    expect(within(step).getByTestId("scorers-note")).toHaveTextContent("Changes here apply at once. They are not part of the draft or a publish.");
    expect(await within(step).findByTestId("attached-scorer")).toHaveTextContent("polite");
    expect(within(step).getByTestId("suggested-rules")).toBeInTheDocument();
    expect(within(step).getByRole("button", { name: "Suggest rules" })).toBeInTheDocument();
    // Nothing is rendered below the editor any more: the only Scorers region is the step itself.
    expect(screen.getAllByRole("region", { name: "Scorers" })).toHaveLength(1);
    expect(step.closest("[data-testid=agent-stepper]")).not.toBeNull();
  });

  it("never marks the draft dirty: moving to it and back, and attaching, leave the form clean and save nothing", async () => {
    const onDirtyChange = vi.fn();
    const onSubmit = vi.fn(async () => undefined);
    vi.mocked(attachScorer).mockResolvedValue([attached, { ...attached, id: "s2", name: "short" }]);
    render(<Host start="tools" onDirtyChange={onDirtyChange} onSubmit={onSubmit} />);
    const nav = screen.getByRole("navigation", { name: "Editor steps" });
    fireEvent.click(within(nav).getByRole("button", { name: /^Scorers/ }));
    await screen.findByTestId("attached-scorer");
    expect(within(nav).getByRole("button", { name: /^Scorers/ })).toHaveTextContent("Applies at once");
    expect(within(nav).getByRole("button", { name: /^Scorers/ })).not.toHaveAccessibleName(/needs attention|error/);
    fireEvent.change(screen.getByLabelText("Scorer"), { target: { value: "s2" } });
    fireEvent.click(screen.getByRole("button", { name: "Attach" }));
    await waitFor(() => expect(attachScorer).toHaveBeenCalledWith("a1", "s2", 1));
    fireEvent.click(within(nav).getByRole("button", { name: /^Tools/ }));
    expect(onDirtyChange.mock.calls.every(([dirty]) => dirty === false)).toBe(true);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("Enter in the sample field attaches and does not save the draft", async () => {
    const onSubmit = vi.fn(async () => undefined);
    vi.mocked(attachScorer).mockResolvedValue([attached]);
    render(<Host onSubmit={onSubmit} />);
    await screen.findByTestId("attached-scorer");
    fireEvent.change(screen.getByLabelText("Scorer"), { target: { value: "s2" } });
    fireEvent.keyDown(screen.getByLabelText("Sample %"), { key: "Enter" });
    await waitFor(() => expect(attachScorer).toHaveBeenCalled());
    await act(async () => undefined);
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("a read-only viewer sees the attached scorers without edit controls", async () => {
    render(<Host readOnly />);
    expect(await screen.findByTestId("attached-scorer")).toHaveTextContent("polite");
    expect(screen.queryByRole("button", { name: /Detach scorer/ })).toBeNull();
    expect(screen.queryByRole("group", { name: "Attach a scorer" })).toBeNull();
    expect(screen.queryByTestId("suggested-rules")).toBeNull();
  });

  it("asks a new agent to be saved first, without loading anything", async () => {
    render(<Host agentId="" />);
    expect(within(region()).getByTestId("scorers-save-first")).toHaveTextContent("Save the agent first to attach scorers.");
    expect(listAgentScorers).not.toHaveBeenCalled();
    expect(screen.queryByTestId("suggested-rules")).toBeNull();
  });

  it("is listed by the phone layout's step select", () => {
    render(<Host layout="compact" start="tools" />);
    const select = screen.getByTestId("stepper-select") as HTMLSelectElement;
    const options = optionsOf(select);
    expect(options.map((o) => o.value)).toContain("scorers");
    expect(options[options.findIndex((o) => o.value === "tools") + 1].value).toBe("scorers");
    fireEvent.change(select, { target: { value: "scorers" } });
    expect(region()).toBeVisible();
  });

  it("has no accessibility violations", async () => {
    const { container } = render(<Host />);
    await screen.findByTestId("attached-scorer");
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
