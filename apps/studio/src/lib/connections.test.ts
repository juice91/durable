import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ConnectionError,
  checkText,
  CHECK_CODE_TEXT,
  createConnection,
  deleteConnection,
  listConnections,
  listServices,
  resultText,
  testConnection,
  updateConnection,
} from "./connections";

const fetchMock = vi.fn();
beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
});
afterEach(() => {
  fetchMock.mockReset();
  vi.unstubAllGlobals();
});
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const calls = () => fetchMock.mock.calls.map(([url, init]) => `${(init?.method as string) ?? "GET"} ${String(url).replace(/^.*?\/api\/v1/, "")}`);

describe("connection calls", () => {
  it("asks for usages only when told to", async () => {
    fetchMock.mockImplementation(async () => json({ items: [] }));
    await listConnections();
    await listConnections({ usages: true });
    await listServices();
    expect(calls()).toEqual(["GET /settings/connections", "GET /settings/connections?usages=true", "GET /settings/connections/services"]);
  });

  it("posts a test body and answers the result", async () => {
    fetchMock.mockResolvedValue(json({ ok: false, status: 404, error_code: "connection_test_failed" }));
    const body = { service: "custom", kind: "none", base_url: "https://api.example.com", config: {}, credential_refs: {}, values: {} };
    await expect(testConnection(body)).resolves.toEqual({ ok: false, status: 404, error_code: "connection_test_failed" });
    expect(calls()).toEqual(["POST /settings/connections/test"]);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual(body);
  });

  it("carries the users of a refused delete", async () => {
    fetchMock.mockResolvedValue(json({ code: "connection_in_use", detail: "the connection is in use", errors: [{ kind: "workflow", id: "w1", name: "Sync CRM" }] }, 409));
    const error = await deleteConnection("c1").catch((reason: unknown) => reason);
    expect(error).toBeInstanceOf(ConnectionError);
    expect((error as ConnectionError).code).toBe("connection_in_use");
    expect((error as ConnectionError).users).toEqual([{ kind: "workflow", id: "w1", name: "Sync CRM" }]);
  });

  it("words each code the API answers", async () => {
    for (const code of ["connection_test_failed", "connection_host_refused", "connection_mode_unsupported", "auth_conflict", "secret_unreadable",
      "secret_missing", "connection_service_mismatch", "connection_target_invalid", "connection_not_found", "connection_disabled",
      "connection_auth_failed", "connection_unreachable", "connection_response_invalid", "connection_in_use", "secret_reserved", "secret_not_found"]) {
      expect(CHECK_CODE_TEXT[code], code).toBeTruthy();
    }
    fetchMock.mockResolvedValue(json({ code: "connection_name_conflict", detail: "a connection with this name exists" }, 409));
    await expect(createConnection({ name: "crm", service: "custom", kind: "none", config: {}, credential_refs: {}, enabled: true })).rejects.toThrow("A connection with this name already exists.");
  });

  it("shows the API's fixed message for an invalid request", async () => {
    fetchMock.mockResolvedValue(json({ code: "invalid_request", detail: "a credential is missing: token" }, 422));
    await expect(updateConnection("c1", { name: "x" })).rejects.toThrow("a credential is missing: token");
  });

  it("puts the HTTP status into a test or check result", () => {
    expect(resultText({ ok: true, status: 200, error_code: null })).toBe("Connection OK (HTTP 200).");
    expect(resultText({ ok: true, error_code: null })).toBe("Connection OK.");
    expect(resultText({ ok: false, status: 404, error_code: "connection_test_failed" })).toContain("HTTP 404");
    expect(resultText({ ok: false, status: null, error_code: "secret_missing" })).toBe(CHECK_CODE_TEXT.secret_missing);
    expect(resultText({ ok: false, status: null, error_code: "weird_code" })).toContain("weird_code");
    expect(checkText("weird_code")).toContain("weird_code");
  });
});
