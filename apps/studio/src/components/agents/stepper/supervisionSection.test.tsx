// The editor's Supervision section (docs/agents/supervision.md): spec.supervision, left out while every setting is the
// default, plus the workflow management capability among the built-in tools.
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
vi.mock("@/lib/mcpServers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/mcpServers")>();
  return { ...actual, mcpServers: { ...actual.mcpServers, list: vi.fn(() => Promise.resolve([])), test: vi.fn() } };
});

import type { AgentSpec } from "@/lib/api";
import { listTools, type ToolDefinition } from "@/lib/tools";
import { chooseValue } from "@/test/select";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { AgentEditor } from "../AgentEditor";
import { supervisionProblems, supervisionValue, supervisionSummary } from "../supervision";

const TOOLS: ToolDefinition[] = [
  { id: "clock.now", title: "Clock", description: "", side_effect: false, external_idempotent: true, input_schema: {}, allowed: true },
  { id: "workflows.manage", title: "Manage workflows", description: "", side_effect: false, external_idempotent: false, input_schema: {}, allowed: true },
];

const PLAIN = {
  spec_version: 1,
  name: "Bot",
  instructions: "Watch",
  model: { provider: "test", name: "echo" },
  tools: ["workflows.manage"],
  model_settings: { temperature: null, max_tokens: null },
} as unknown as AgentSpec;

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listTools).mockResolvedValue(TOOLS);
});

async function setup(initial: AgentSpec = PLAIN) {
  const saved: Record<string, unknown>[] = [];
  const view = render(
    <AgentEditor
      initialData={initial}
      onSubmit={async (spec: AgentSpec) => {
        saved.push(spec as unknown as Record<string, unknown>);
      }}
      submitLabel="Save draft"
      stepper={{ activeStep: "tools", onStepChange: () => undefined, layout: "nav" }}
    />,
  );
  await act(async () => undefined);
  return { ...view, saved };
}

const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await act(async () => undefined);
};
const section = () => screen.getByTestId("supervision-section");

describe("supervisionValue", () => {
  it("is left out when every setting is the default", () => {
    expect(supervisionValue({})).toBeUndefined();
    expect(
      supervisionValue({ change_approval: "every_change", notify_on: ["attention", "failure", "approval_needed"], on_failure: { mode: "notify_only" } }),
    ).toBeUndefined();
  });

  it("keeps the notify events in the server's order and drops what a mode does not use", () => {
    expect(supervisionValue({ notify_on: ["failure", "attention"] })).toEqual({
      change_approval: "every_change",
      notify_on: ["attention", "failure"],
      on_failure: { mode: "notify_only" },
    });
    expect(supervisionValue({ change_approval: "first_publish", on_failure: { mode: "notify_only", failures: 3 } })?.on_failure).toEqual({ mode: "notify_only" });
  });

  it("finds a digest time and a failure count the server would refuse", () => {
    const spec = { supervision: { digest: { time: "25:00", timezone: "" }, on_failure: { mode: "pause_after", failures: 0 } } } as unknown as AgentSpec;
    expect(supervisionProblems(spec).map((p) => p.field)).toEqual(["digest-time", "digest-timezone", "failures"]);
  });

  it("summarises the settings in words", () => {
    expect(supervisionSummary(undefined)).toEqual([
      "Asks before every change",
      "Notifies on attention, failure, approval needed",
      "No digest",
      "On failure: notify only",
    ]);
  });
});

describe("Supervision section", () => {
  it("shows the defaults with a line of explanation each and saves an untouched agent unchanged", async () => {
    const { saved } = await setup();
    const shown = within(section());
    expect(shown.getByLabelText("Change approval")).toBeInTheDocument();
    expect(shown.getByText(/Publishing or activating a workflow waits for a person/)).toBeInTheDocument();
    for (const label of ["Attention", "Failure", "Approval needed"]) expect(shown.getByLabelText(label)).toBeChecked();
    expect(shown.getByLabelText("Daily digest")).not.toBeChecked();
    await save();
    expect(JSON.stringify(saved[0])).toBe(JSON.stringify(PLAIN));
  });

  it("writes each setting and removes the section again at the defaults", async () => {
    const { saved } = await setup();
    const shown = within(section());
    chooseValue(shown.getByLabelText("Change approval"), "first_publish");
    fireEvent.click(shown.getByLabelText("Approval needed"));
    fireEvent.click(shown.getByLabelText("Daily digest"));
    fireEvent.change(shown.getByLabelText("Digest time (HH:MM)"), { target: { value: "07:15" } });
    fireEvent.change(shown.getByLabelText("Digest time zone"), { target: { value: "Asia/Taipei" } });
    chooseValue(shown.getByLabelText("On failure"), "pause_after");
    fireEvent.change(shown.getByLabelText("Failures before pausing (1–20)"), { target: { value: "4" } });
    await save();
    expect(saved[0].supervision).toEqual({
      change_approval: "first_publish",
      notify_on: ["attention", "failure"],
      digest: { time: "07:15", timezone: "Asia/Taipei" },
      on_failure: { mode: "pause_after", failures: 4 },
    });
    chooseValue(shown.getByLabelText("Change approval"), "every_change");
    fireEvent.click(shown.getByLabelText("Approval needed"));
    fireEvent.click(shown.getByLabelText("Daily digest"));
    chooseValue(shown.getByLabelText("On failure"), "notify_only");
    await save();
    expect(saved[1]).not.toHaveProperty("supervision");
  });

  it("does not save a digest time that cannot be", async () => {
    const { saved } = await setup();
    fireEvent.click(within(section()).getByLabelText("Daily digest"));
    fireEvent.change(within(section()).getByLabelText("Digest time (HH:MM)"), { target: { value: "9am" } });
    await save();
    expect(saved).toHaveLength(0);
    expect(within(section()).getByText("Use HH:MM, from 00:00 to 23:59")).toBeInTheDocument();
  });

  it("is a capability among the tools, with no per-call approval toggle of its own", async () => {
    await setup({ ...PLAIN, tools: [] } as unknown as AgentSpec);
    const row = () => document.querySelector('[data-tool-id="workflows.manage"]') as HTMLElement;
    expect(within(section()).getByText(/turn on Manage workflows/i)).toBeInTheDocument();
    fireEvent.click(within(row()).getByRole("checkbox", { name: "Manage workflows (workflows.manage)" }));
    expect(within(row()).queryByRole("checkbox", { name: /Require approval/ })).not.toBeInTheDocument();
    expect(within(section()).queryByText(/turn on Manage workflows/i)).not.toBeInTheDocument();
  });

  it("has no accessibility violations", async () => {
    await setup({ ...PLAIN, supervision: { digest: { time: "08:00", timezone: "UTC" }, on_failure: { mode: "pause_after", failures: 2 } } } as unknown as AgentSpec);
    await expectNoAxeViolations(section());
  }, AXE_TIMEOUT_MS);
});
