import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import "@testing-library/jest-dom";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import type { ModelOption } from "@/components/agents/specSections";
import { ModelPicker } from "./ModelPicker";

afterEach(cleanup);

const model = (name: string, function_calling?: boolean | null): ModelOption => ({
  id: `litellm:${name}`, provider: "litellm", name, wildcard: false, source: "discovered", description: null, function_calling,
});
const MODELS = [model("able", true), model("unable", false), model("silent", null), model("older")];

const picker = (name: string, toolHint = true) => (
  <ModelPicker providerId="p" modelId="m" provider="litellm" name={name} models={MODELS} providers={[]} toolHint={toolHint} onChange={() => undefined} />
);

describe("ModelPicker tool calling hint", () => {
  it.each([
    ["unable", "no tools"],
    ["silent", "tools unknown"],
  ])("says %s has %s, and the model field is described by it", (name, label) => {
    render(picker(name));
    expect(screen.getByTestId("model-picker-tools")).toHaveTextContent(label);
    expect(screen.getByLabelText("Model name")).toHaveAccessibleDescription(expect.stringContaining(label));
  });

  it.each(["able", "older", "typed-by-hand"])("says nothing for %s", (name) => {
    render(picker(name));
    expect(screen.queryByTestId("model-picker-tools")).toBeNull();
  });

  it("marks the models in the list", async () => {
    render(picker("able"));
    fireEvent.click(screen.getByLabelText("Model name"));
    const options = within(await screen.findByRole("listbox")).getAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["able", "unableno tools", "silenttools unknown", "older"]);
  });

  it("stays out of pickers for models that need no tools", () => {
    render(picker("unable", false));
    expect(screen.queryByTestId("model-picker-tools")).toBeNull();
  });

  it("has no axe violations", async () => {
    const { container } = render(picker("unable"));
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
