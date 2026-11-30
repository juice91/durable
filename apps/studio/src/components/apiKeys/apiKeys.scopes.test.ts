import { describe, expect, it } from "vitest";
import { buildApiKeyCreate } from "@/lib/apiKeys";
import { allowedScopes, PERSONAL_SCOPES } from "@/lib/personalApiKeys";

const base = { name: "x", access: "all" as const, agentIds: [], workflowIds: [], origins: "", expiresAt: null };

describe("the deliberately named key scopes", () => {
  it("are off unless asked for", () => {
    expect(buildApiKeyCreate({ ...base, mcp: true, manage: true })).toEqual({ ok: true, body: { name: "x", scopes: ["agui:run", "mcp", "manage"] } });
  });

  it("are added to the key that asks for them", () => {
    expect(buildApiKeyCreate({ ...base, manage: true, publish: true })).toEqual({ ok: true, body: { name: "x", scopes: ["agui:run", "mcp", "manage", "publish"] } });
    expect(buildApiKeyCreate({ ...base, approvals: true })).toEqual({ ok: true, body: { name: "x", scopes: ["agui:run", "approvals:own"] } });
  });

  it("belong to editors and admins on a personal key", () => {
    for (const scope of ["publish", "approvals:own"] as const) {
      expect(PERSONAL_SCOPES.map((entry) => entry.scope)).toContain(scope);
      expect(allowedScopes(["editor"]).has(scope)).toBe(true);
      expect(allowedScopes(["viewer"]).has(scope)).toBe(false);
    }
  });
});
