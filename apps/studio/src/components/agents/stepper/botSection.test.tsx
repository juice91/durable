// The editor's Bot section (docs/agents/supervision.md): spec.bot marks the agent as a Bot, so an empty section is
// kept and no section is saved while the toggle is off.
import React from "react";
import "@testing-library/jest-dom";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/agents/a1/editor",
  useSearchParams: () => new URLSearchParams(),
  useParams: () => ({ id: "a1" }),
}));
vi.mock("../specSections", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../specSections")>()),
  fetchModels: vi.fn(() => Promise.resolve([])),
}));

import type { AgentSpec } from "@/lib/api";
import { expectNoAxeViolations, AXE_TIMEOUT_MS } from "@/test/a11y";
import { AgentEditor } from "../AgentEditor";
import { botProblems, botValue } from "../bot";
import { stepStatus } from "../specSections";
import { stepForError } from "./registry";

const PLAIN = {
  spec_version: 1,
  name: "News",
  instructions: "Watch",
  model: { provider: "test", name: "echo" },
  tools: [],
  model_settings: { temperature: null, max_tokens: null },
} as unknown as AgentSpec;
const withBot = (bot: Record<string, unknown>) => ({ ...PLAIN, bot }) as unknown as AgentSpec;
// One grapheme of seven code points.
const FAMILY = "\u{1F468}‍\u{1F469}‍\u{1F467}‍\u{1F466}";

beforeEach(() => vi.clearAllMocks());

async function setup(initial: AgentSpec = PLAIN) {
  const saved: Record<string, unknown>[] = [];
  const view = render(
    <AgentEditor
      initialData={initial}
      onSubmit={async (spec: AgentSpec) => {
        saved.push(spec as unknown as Record<string, unknown>);
      }}
      submitLabel="Save draft"
      stepper={{ activeStep: "identity", onStepChange: () => undefined, layout: "nav" }}
    />,
  );
  await act(async () => undefined);
  return { ...view, saved };
}

const save = async () => {
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await act(async () => undefined);
};
const toggle = () => screen.getByRole("checkbox", { name: "Bot" });
const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("botValue", () => {
  it("leaves blank fields out and keeps the template id", () => {
    expect(botValue({ template_id: "daily-news", icon: "", summary: "" })).toEqual({ template_id: "daily-news" });
    expect(botValue({})).toEqual({});
  });

  it("counts an icon in graphemes and a summary in characters", () => {
    expect(botProblems(withBot({ icon: FAMILY.repeat(8), summary: "\u{1F4F0}".repeat(200) }))).toEqual([]);
    expect(botProblems(withBot({ icon: FAMILY.repeat(9), summary: "x".repeat(201) })).map((p) => p.field)).toEqual(["icon", "summary"]);
    expect(botProblems(PLAIN)).toEqual([]);
  });
});

describe("the Bot section", () => {
  it("saves no bot key while the toggle is off", async () => {
    const view = await setup();
    expect(toggle()).not.toBeChecked();
    expect(screen.queryByLabelText(/Icon/)).not.toBeInTheDocument();
    await save();
    expect(view.saved[0]).not.toHaveProperty("bot");
  });

  it("saves an empty section when only the toggle is on", async () => {
    const view = await setup();
    fireEvent.click(toggle());
    await save();
    expect(view.saved[0].bot).toEqual({});
  });

  it("saves the icon and summary", async () => {
    const view = await setup();
    fireEvent.click(toggle());
    type(/Icon/, "\u{1F4F0}");
    type(/Summary/, "Reads the feeds");
    await save();
    expect(view.saved[0].bot).toEqual({ icon: "\u{1F4F0}", summary: "Reads the feeds" });
  });

  it("keeps a stored section, template id included, and removes it when turned off", async () => {
    const bot = { template_id: "daily-news", icon: "\u{1F4F0}" };
    const view = await setup(withBot(bot));
    expect(toggle()).toBeChecked();
    expect(screen.getByLabelText(/Icon/)).toHaveValue("\u{1F4F0}");
    await save();
    expect(view.saved[0].bot).toEqual(bot);
    fireEvent.click(toggle());
    await save();
    expect(view.saved[1]).not.toHaveProperty("bot");
    fireEvent.click(toggle()); // turning it on again brings back what it held
    await save();
    expect(view.saved[2].bot).toEqual(bot);
  });

  it("does not save a value the API would refuse", async () => {
    const view = await setup(withBot({}));
    type(/Icon/, "ABCDEFGHI");
    expect(screen.getByText("At most 8 characters, such as one emoji")).toBeInTheDocument();
    await save();
    expect(view.saved).toHaveLength(0);
    expect(stepStatus("identity", withBot({ icon: "ABCDEFGHI" }))).toEqual({ text: "1 problem", valid: false });
  });

  it("owns the API's errors about the section", () => {
    expect(stepForError("Value error, template_id may use only a-z, 0-9 and -", undefined, [["body", "spec", "bot", "template_id"]])).toBe("identity");
    expect(stepForError("bot.icon: too long")).toBe("identity");
  });

  it("has no axe violations", async () => {
    const view = await setup(withBot({ icon: "\u{1F4F0}", summary: "Reads" }));
    await expectNoAxeViolations(view.container);
  }, AXE_TIMEOUT_MS);
});
