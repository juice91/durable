import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

async function rewrites(): Promise<Array<{ source: string; destination: string }>> {
  vi.resetModules();
  const config = (await import("../../next.config")).default;
  return (await config.rewrites!()) as Array<{ source: string; destination: string }>;
}

describe("next.config rewrites", () => {
  it("forwards the OAuth well-known documents of the MCP endpoint to the API", async () => {
    vi.stubEnv("EAP_API_INTERNAL_URL", "http://api:8000/");
    const found = await rewrites();
    expect(found).toContainEqual({ source: "/api/:path*", destination: "http://api:8000/api/:path*" });
    expect(found).toContainEqual({
      source: "/.well-known/oauth-protected-resource/:path*",
      destination: "http://api:8000/.well-known/oauth-protected-resource/:path*",
    });
    expect(found).toContainEqual({
      source: "/.well-known/oauth-authorization-server/:path*",
      destination: "http://api:8000/.well-known/oauth-authorization-server/:path*",
    });
  });

  it("has no rewrite without an internal API URL (next dev)", async () => {
    vi.stubEnv("EAP_API_INTERNAL_URL", "");
    expect(await rewrites()).toEqual([]);
  });
});
