// The Tools step's "Secrets" field (spec.secrets): choose stored secrets by name, remove them, create one inline, the
// saved spec, who may do what, and accessibility. No value is ever read or shown.
import React from "react";
import "@testing-library/jest-dom";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const may = vi.hoisted(() => ({ create: true }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/agents/a1/editor",
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({ id: "a1" }),
}));
vi.mock("@/lib/permissions", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/permissions")>();
  return { ...actual, useCan: () => may.create };
});
vi.mock("@/lib/secrets", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/secrets")>();
  return { ...actual, listSecrets: vi.fn(), putSecret: vi.fn() };
});
vi.mock("@/lib/tools", () => ({ listTools: vi.fn(async () => []) }));
vi.mock("@/lib/knowledge", () => ({ listKnowledgeBases: vi.fn(async () => []), listEmbeddingModels: vi.fn(async () => []) }));
vi.mock("@/lib/mcpServers", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/mcpServers")>();
  return { ...actual, mcpServers: { ...actual.mcpServers, list: vi.fn(async () => []), test: vi.fn() } };
});
vi.mock("@/components/agents/specSections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/components/agents/specSections")>();
  return { ...actual, fetchProcessorCatalog: vi.fn(() => new Promise(() => undefined)), fetchModels: vi.fn(() => new Promise(() => undefined)) };
});
vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, api: { ...actual.api, agents: { ...actual.api.agents, list: vi.fn(async () => []) } } };
});
vi.mock("@/lib/workflows", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/workflows")>();
  return { ...actual, listWorkflows: vi.fn(async () => []) };
});

import type { AgentSpec } from "@/lib/api";
import { listSecrets, putSecret } from "@/lib/secrets";
import { stepForErrorMessage } from "@/components/agents/specSections";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { AgentEditor } from "../AgentEditor";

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
  may.create = true;
  vi.mocked(listSecrets).mockResolvedValue([
    { name: "crm_token", created_at: "a", updated_at: "b" },
    { name: "mail_key", created_at: "a", updated_at: "b" },
  ]);
  vi.mocked(putSecret).mockResolvedValue({ restarted: [] });
});

function Host({ initial, onSubmit, readOnly }: { initial: AgentSpec; onSubmit: (spec: AgentSpec) => Promise<void>; readOnly?: boolean }) {
  const [step, setStep] = React.useState("tools");
  return <AgentEditor initialData={initial} onSubmit={onSubmit} readOnly={readOnly} submitLabel="Save draft" stepper={{ activeStep: step, onStepChange: setStep, layout: "nav" }} />;
}

async function setup(initial: AgentSpec = PLAIN, readOnly = false) {
  const saved: AgentSpec[] = [];
  const view = render(
    <Host initial={initial} readOnly={readOnly} onSubmit={async (spec) => { saved.push(spec); }} />,
  );
  await act(async () => undefined);
  return { ...view, saved };
}

const field = () => screen.getByTestId("agent-secrets");
const click = async (element: HTMLElement) => {
  fireEvent.click(element);
  await act(async () => undefined);
};
const save = () => click(screen.getByRole("button", { name: "Save draft" }));
const openPicker = async () => {
  const trigger = within(field()).getByRole("combobox", { name: "Add a secret" });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  await act(async () => undefined);
  return screen.getAllByRole("option").map((option) => option.textContent);
};
const choose = async (name: string) => {
  await openPicker();
  await click(screen.getByRole("option", { name }));
};

describe("Tools step secrets", () => {
  it("chooses stored secrets by name, removes them, and saves the names only", async () => {
    const { saved } = await setup();
    await choose("mail_key");
    await choose("crm_token");
    expect(within(field()).getByRole("list", { name: "Chosen secrets" })).toHaveTextContent("mail_keycrm_token");
    await save();
    expect(saved[0].secrets).toEqual(["mail_key", "crm_token"]);
    await click(within(field()).getByRole("button", { name: "Remove secret mail_key" }));
    await save();
    expect(saved[1].secrets).toEqual(["crm_token"]);
    // Removing the last one leaves the key out, so the spec hash is that of an agent that never had it.
    await click(within(field()).getByRole("button", { name: "Remove secret crm_token" }));
    await save();
    expect(saved[2]).not.toHaveProperty("secrets");
  });

  it("does not offer a chosen secret again", async () => {
    await setup({ ...PLAIN, secrets: ["crm_token"] } as AgentSpec);
    expect(await openPicker()).toEqual(["Choose a stored secret…", "mail_key", "Create new secret…"]);
  });

  it("creates a secret inline, chooses it, and Enter does not submit the agent", async () => {
    const { saved } = await setup();
    await choose("Create new secret…");
    fireEvent.change(within(field()).getByLabelText("New secret name"), { target: { value: "new_key" } });
    fireEvent.change(within(field()).getByLabelText("New secret value"), { target: { value: "fake-value-0001" } });
    fireEvent.keyDown(within(field()).getByLabelText("New secret value"), { key: "Enter" });
    await act(async () => undefined);
    expect(putSecret).toHaveBeenCalledWith("new_key", "fake-value-0001", undefined, { createOnly: true });
    expect(saved).toEqual([]);
    expect(document.body).not.toHaveTextContent("fake-value-0001");
    await save();
    expect(saved[0].secrets).toEqual(["new_key"]);
  });

  it("someone who may not create secrets can still choose one", async () => {
    may.create = false;
    const { saved } = await setup();
    expect(await openPicker()).toEqual(["Choose a stored secret…", "crm_token", "mail_key"]);
    await click(screen.getByRole("option", { name: "crm_token" }));
    await save();
    expect(saved[0].secrets).toEqual(["crm_token"]);
  });

  it("is disabled, names still shown, for someone who may not edit the agent", async () => {
    await setup({ ...PLAIN, secrets: ["crm_token"] } as AgentSpec, true);
    expect(within(field()).getByRole("button", { name: "Remove secret crm_token" })).toBeDisabled();
    expect(within(field()).getByRole("combobox", { name: "Add a secret" })).toBeDisabled();
  });

  it("routes the API's refusals of the field to this step", () => {
    for (const message of ["secrets[0]: String should match pattern", "Value error, secrets must be unique"]) {
      expect(stepForErrorMessage(message)).toBe("tools");
    }
  });

  it("has no accessibility violations", async () => {
    await setup({ ...PLAIN, secrets: ["crm_token"] } as AgentSpec);
    await expectNoAxeViolations(field());
  }, AXE_TIMEOUT_MS);
});
