import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import "@testing-library/jest-dom";
import { cleanup, render, screen } from "@testing-library/react";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import type { ModelOption } from "@/components/agents/specSections";
import type { ModelCapabilities } from "@/lib/attachments";
import { ModelPicker } from "./ModelPicker";

afterEach(cleanup);

const model = (name: string, capabilities?: ModelCapabilities): ModelOption => ({
  id: `litellm:${name}`, provider: "litellm", name, wildcard: false, source: "discovered", description: null, capabilities,
});
const at = "2026-12-01T08:30:00+00:00";
const MODELS = [
  model("seen", { image: true, pdf: false, source: "probe", probed_at: at }),
  model("blind", { image: false, pdf: false, source: "probe", probed_at: at }),
  model("new", { image: false, pdf: false, source: "unknown" }),
  model("claude", { image: true, pdf: true, source: "static" }),
  model("older"),
];

const picker = (name: string) => (
  <ModelPicker providerId="p" modelId="m" provider="litellm" name={name} models={MODELS} providers={[]} onChange={() => undefined} />
);

describe("ModelPicker image input hint", () => {
  it.each([
    ["seen", "Takes images (probed 2026-12-01)."],
    ["blind", "Takes no images (probed 2026-12-01)."],
    ["new", "Image input is not known: images cannot be attached until an operator declares or probes this model."],
  ])("says for %s: %s", (name, text) => {
    render(picker(name));
    expect(screen.getByTestId("model-picker-images")).toHaveTextContent(text);
    expect(screen.getByLabelText("Model name")).toHaveAccessibleDescription(expect.stringContaining(text));
  });

  it.each(["claude", "older", "typed-by-hand"])("says nothing for %s", (name) => {
    render(picker(name));
    expect(screen.queryByTestId("model-picker-images")).toBeNull();
  });

  it("has no axe violations", async () => {
    const { container } = render(picker("blind"));
    await expectNoAxeViolations(container);
  }, AXE_TIMEOUT_MS);
});
