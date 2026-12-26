// The Tools step's "Connections" field (spec.connections): the connections a step can use, by name.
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
vi.mock("@/lib/connections", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/connections")>();
  return { ...actual, listConnections: vi.fn(), listServices: vi.fn() };
});
vi.mock("@/lib/secrets", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/secrets")>();
  return { ...actual, listSecrets: vi.fn(async () => []) };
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
import { listConnections, listServices, type Connection, type ServiceInfo } from "@/lib/connections";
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

const service = (id: string, usable: boolean): ServiceInfo => ({ id, title: id, kind: null, base_url: null, own_base_url: true, fields: [], settings: [], usable_in_steps: usable });
const row = (name: string, over: Partial<Connection> = {}): Connection => ({
  id: name, name, kind: "api_token", service: "custom", base_url: "https://api.example.com", config: {}, credential_refs: {}, enabled: true,
  last_used_at: null, last_checked_at: null, last_status: null, last_error_code: null, created_at: "a", updated_at: "a", ...over,
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(listServices).mockResolvedValue([service("custom", true), service("acme_catalog", false)]);
  vi.mocked(listConnections).mockResolvedValue([
    row("crm"),
    row("billing", { kind: "none" }),
    row("catalogue", { kind: "oauth2_client_credentials", service: "acme_catalog" }),
    row("catalogue-token", { service: "acme_catalog" }),
    row("off", { enabled: false }),
    row("source-only", { kind: "oauth2_client_credentials" }),
  ]);
});

function Host({ initial, onSubmit, readOnly }: { initial: AgentSpec; onSubmit: (spec: AgentSpec) => Promise<void>; readOnly?: boolean }) {
  const [step, setStep] = React.useState("tools");
  return <AgentEditor initialData={initial} onSubmit={onSubmit} readOnly={readOnly} submitLabel="Save draft" stepper={{ activeStep: step, onStepChange: setStep, layout: "nav" }} />;
}

async function setup(initial: AgentSpec = PLAIN, readOnly = false) {
  const saved: AgentSpec[] = [];
  render(<Host initial={initial} readOnly={readOnly} onSubmit={async (spec) => { saved.push(spec); }} />);
  await act(async () => undefined);
  await act(async () => undefined);
  return { saved };
}

const field = () => screen.getByTestId("agent-connections");
const click = async (element: HTMLElement) => {
  fireEvent.click(element);
  await act(async () => undefined);
};
const save = () => click(screen.getByRole("button", { name: "Save draft" }));
const openPicker = async () => {
  const trigger = within(field()).getByRole("combobox", { name: "Add a connection" });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: "ArrowDown" });
  await act(async () => undefined);
  return screen.getAllByRole("option").map((option) => option.textContent);
};
const choose = async (name: string) => {
  await openPicker();
  await click(screen.getByRole("option", { name }));
};

describe("Tools step connections", () => {
  it("offers only enabled connections a step can use", async () => {
    await setup();
    expect(await openPicker()).toEqual(["Choose a connection…", "billing", "crm"]);
  });

  it("saves the names, and leaves the key out when there is none", async () => {
    const { saved } = await setup();
    await save();
    expect(saved[0]).not.toHaveProperty("connections");
    await choose("crm");
    await save();
    expect(saved[1].connections).toEqual(["crm"]);
    await click(within(field()).getByRole("button", { name: "Remove connection crm" }));
    await save();
    expect(saved[2]).not.toHaveProperty("connections");
  });

  it("keeps a listed connection that cannot be used visible, with why, and removable", async () => {
    const { saved } = await setup({ ...PLAIN, connections: ["crm", "gone", "off", "source-only"] } as AgentSpec);
    const item = (name: string) => within(field()).getByText(name, { exact: true }).closest("li") as HTMLElement;
    expect(item("crm")).not.toHaveTextContent(/No connection|Disabled|cannot use/);
    expect(item("gone")).toHaveTextContent("No connection with this name.");
    expect(item("off")).toHaveTextContent("Disabled.");
    expect(item("source-only")).toHaveTextContent("A step cannot use this connection.");
    await click(within(field()).getByRole("button", { name: "Remove connection gone" }));
    await save();
    expect(saved[0].connections).toEqual(["crm", "off", "source-only"]);
  });

  it("says nothing about a connection while the list is not read", async () => {
    vi.mocked(listConnections).mockReturnValue(new Promise(() => undefined));
    await setup({ ...PLAIN, connections: ["crm"] } as AgentSpec);
    expect(field()).not.toHaveTextContent("No connection with this name.");
  });

  it("is disabled for someone who may not edit the agent", async () => {
    await setup({ ...PLAIN, connections: ["crm"] } as AgentSpec, true);
    expect(within(field()).getByRole("button", { name: "Remove connection crm" })).toBeDisabled();
    expect(within(field()).getByRole("combobox", { name: "Add a connection" })).toBeDisabled();
  });

  it("routes the API's refusals of the field to this step", () => {
    for (const message of ["connections[0]: String should match pattern", "Value error, connections must be unique"]) {
      expect(stepForErrorMessage(message)).toBe("tools");
    }
  });

  it("has no accessibility violations", async () => {
    await setup({ ...PLAIN, connections: ["crm", "gone"] } as AgentSpec);
    await expectNoAxeViolations(field());
  }, AXE_TIMEOUT_MS);
});
