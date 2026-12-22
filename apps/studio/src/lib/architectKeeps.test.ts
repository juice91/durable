// An Architect form round trip keeps what its spec states, the sections it has no field for included (the API keeps
// the rest of the draft).
import { describe, expect, it } from "vitest";
import { formToSpec, specToForm, storedSpecToArchitect, type ArchitectAgentSpec } from "./architect";

const KB = "00000000-0000-0000-0000-0000000000a1";
const SCHEMA = { type: "object", properties: { s: { type: "string" } } };
const STORED = {
  name: "News",
  instructions: "Read.",
  model: { provider: "test", name: "echo" },
  tools: [],
  knowledge_bases: [{ id: KB, top_k: 3 }],
  output: { json_schema: SCHEMA, name: "report" },
  bot: { icon: "A", summary: "News." },
  supervision: { change_approval: "first_publish" },
};

describe("the Architect form", () => {
  it("reads the Bot, supervision, output schema and knowledge base ids of a stored spec", () => {
    const spec = storedSpecToArchitect(STORED, "news");
    expect(spec.bot).toEqual(STORED.bot);
    expect(spec.supervision).toEqual(STORED.supervision);
    expect(spec.output_schema).toEqual(SCHEMA);
    expect(spec.knowledge_bases).toEqual([KB]);
  });

  it("saves them back unchanged", () => {
    const spec = storedSpecToArchitect(STORED, "news");
    const saved = formToSpec(specToForm(spec));
    expect(saved.bot).toEqual(STORED.bot);
    expect(saved.supervision).toEqual(STORED.supervision);
    expect(saved.output_schema).toEqual(SCHEMA);
    expect(saved.knowledge_bases).toEqual([KB]);
  });

  it("keeps an empty Bot section, and states none for an agent without them", () => {
    expect(formToSpec(specToForm(storedSpecToArchitect({ ...STORED, bot: {} }, "news"))).bot).toEqual({});
    const plain: ArchitectAgentSpec = storedSpecToArchitect({ name: "P", instructions: "x" }, "p");
    const saved = formToSpec(specToForm(plain));
    for (const key of ["bot", "supervision", "output_schema"]) expect(saved).not.toHaveProperty(key);
  });

  it("keeps null answers of a drafter out of the saved spec", () => {
    const saved = formToSpec(specToForm({ name: "P", instructions: "x", bot: null, supervision: null, output_schema: null }));
    for (const key of ["bot", "supervision", "output_schema"]) expect(saved).not.toHaveProperty(key);
  });

  it("reads and saves back the structured output mode of a stored spec", () => {
    const stored = { ...STORED, output: { json_schema: SCHEMA, mode: "prompted" } };
    const spec = storedSpecToArchitect(stored, "news");
    expect(spec.output_mode).toBe("prompted");
    expect(formToSpec(specToForm(spec)).output_mode).toBe("prompted");
  });

  it("states no output mode when none is set, or a drafter answers null", () => {
    expect(formToSpec(specToForm(storedSpecToArchitect(STORED, "news")))).not.toHaveProperty("output_mode");
    const drafted = { name: "P", instructions: "x", output_schema: SCHEMA, output_mode: null };
    expect(formToSpec(specToForm(drafted))).not.toHaveProperty("output_mode");
  });
});

describe("connections", () => {
  it("carries a drafted spec's connections through the form, and states none when the spec states none", () => {
    const drafted: ArchitectAgentSpec = { name: "P", instructions: "x", connections: ["crm"] };
    expect(formToSpec(specToForm(drafted)).connections).toEqual(["crm"]);
    expect(formToSpec(specToForm({ name: "P", instructions: "x", connections: [] })).connections).toEqual([]);
    expect(formToSpec(specToForm({ name: "P", instructions: "x" }))).not.toHaveProperty("connections");
  });
});
