import React from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { chooseRowAction } from "@/test/rowMenu";
import { AXE_TIMEOUT_MS, expectNoAxeViolations } from "@/test/a11y";
import type { OAuthClient } from "@/lib/oauthClients";
import { OAuthClientsSection } from "./OAuthClientsSection";

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const SECRET = "fake-client-secret-0123456789";

function client(over: Partial<OAuthClient> = {}): OAuthClient {
  return {
    id: "oc_1", name: "ChatGPT", redirect_uris: ["https://chat.example.test/cb"], token_endpoint_auth_method: "none", allowed_scopes: ["architect"],
    loopback_allowed: false, enabled: true, created_at: "2026-12-07T10:00:00Z", active_connections: 0, ...over,
  };
}

let stored: OAuthClient[];
let listStatus: number;
/** When set, the next PATCH answers this instead of applying the change. */
let patchRefusal: Response | null;
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  vi.stubEnv("NEXT_PUBLIC_EAP_DEV_TOKEN", "Bearer dev:t1:u1");
  stored = [client()];
  listStatus = 200;
  patchRefusal = null;
  fetchMock = vi.fn(async (input: string, init: RequestInit = {}) => {
    const url = String(input);
    const method = init.method ?? "GET";
    if (!url.includes("/platform/oauth-clients")) return json({}, 404);
    if (method === "GET") return listStatus === 200 ? json({ items: stored }) : json({ detail: "not allowed", code: "forbidden" }, listStatus);
    if (method === "POST") {
      const body = JSON.parse(String(init.body));
      const made = client({ id: "oc_new", name: body.name, redirect_uris: body.redirect_uris, token_endpoint_auth_method: body.auth_method, allowed_scopes: body.allowed_scopes });
      stored = [made, ...stored];
      return json({ ...made, client_secret: body.auth_method === "none" ? null : SECRET }, 201);
    }
    const patch = /oauth-clients\/([^/]+)$/.exec(url);
    if (patch && method === "PATCH") {
      if (patchRefusal) return patchRefusal;
      const change = JSON.parse(String(init.body));
      stored = stored.map((c) => (c.id === patch[1] ? { ...c, ...change } : c));
      return json(stored.find((c) => c.id === patch[1]));
    }
    if (patch && method === "DELETE") {
      stored = stored.filter((c) => c.id !== patch[1]);
      return new Response(null, { status: 204 });
    }
    return json({}, 404);
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("OAuth clients (platform admin)", () => {
  it("lists name, client id, redirect URIs, scopes and whether it is enabled", async () => {
    render(<OAuthClientsSection />);
    const row = await screen.findByTestId("oauth-client-row");
    expect(row).toHaveTextContent("ChatGPT");
    expect(within(row).getByTestId("oauth-client-id")).toHaveTextContent("oc_1");
    expect(row).toHaveTextContent("https://chat.example.test/cb");
    expect(row).toHaveTextContent("architect");
    expect(within(row).getByTestId("oauth-client-status")).toHaveTextContent("Enabled");
  });

  it("registers a confidential client and shows its secret once, masked, never in the list or storage", async () => {
    render(<OAuthClientsSection />);
    await screen.findByTestId("oauth-client-row");
    fireEvent.click(screen.getByTestId("oauth-client-create"));
    const dialog = await screen.findByTestId("oauth-client-dialog");
    fireEvent.change(within(dialog).getByTestId("oauth-client-name"), { target: { value: "Server app" } });
    fireEvent.change(within(dialog).getByTestId("oauth-client-uris"), { target: { value: "https://app.example.test/cb\nhttps://app.example.test/cb2" } });
    fireEvent.change(within(dialog).getByTestId("oauth-client-method"), { target: { value: "client_secret_post" } });
    fireEvent.click(within(dialog).getByTestId("oauth-client-submit"));

    const once = await screen.findByTestId("oauth-client-once");
    expect(once).toHaveTextContent(/won't see the client secret again/);
    const field = within(screen.getByTestId("oauth-client-secret")).getByLabelText("Client secret") as HTMLInputElement;
    expect(field.value).toBe(SECRET);
    expect(field.type).toBe("password"); // masked until the person shows it
    fireEvent.click(screen.getByTestId("oauth-client-secret-toggle"));
    expect(field.type).toBe("text");
    // The request carried what was typed; the list behind the dialog has the client, without the secret.
    const post = fetchMock.mock.calls.find(([, init]) => init?.method === "POST")!;
    expect(JSON.parse(String(post[1].body))).toMatchObject({ name: "Server app", auth_method: "client_secret_post", redirect_uris: ["https://app.example.test/cb", "https://app.example.test/cb2"], allowed_scopes: ["architect"] });
    expect(screen.getByTestId("oauth-clients-list").textContent).not.toContain(SECRET);
    expect(screen.getByTestId("oauth-clients-list")).toHaveTextContent("Server app");

    fireEvent.click(screen.getByTestId("oauth-client-done"));
    await waitFor(() => expect(screen.queryByTestId("oauth-client-dialog")).toBeNull());
    expect(document.body.innerHTML).not.toContain(SECRET);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("a public client has no secret to show", async () => {
    render(<OAuthClientsSection />);
    await screen.findByTestId("oauth-client-row");
    fireEvent.click(screen.getByTestId("oauth-client-create"));
    const dialog = await screen.findByTestId("oauth-client-dialog");
    fireEvent.change(within(dialog).getByTestId("oauth-client-name"), { target: { value: "Desktop" } });
    fireEvent.change(within(dialog).getByTestId("oauth-client-uris"), { target: { value: "https://d.example.test/cb" } });
    fireEvent.click(within(dialog).getByTestId("oauth-client-submit"));
    expect(await screen.findByTestId("oauth-client-once")).toHaveTextContent(/public client: it has no secret/);
    expect(screen.queryByTestId("oauth-client-secret")).toBeNull();
    expect(screen.getByTestId("oauth-client-new-id")).toHaveTextContent("oc_new");
  });

  it("asks for a name and a redirect URI before sending anything", async () => {
    render(<OAuthClientsSection />);
    await screen.findByTestId("oauth-client-row");
    fireEvent.click(screen.getByTestId("oauth-client-create"));
    const dialog = await screen.findByTestId("oauth-client-dialog");
    fireEvent.change(within(dialog).getByTestId("oauth-client-name"), { target: { value: "X" } });
    fireEvent.submit(within(dialog).getByTestId("oauth-client-form"));
    expect(await within(dialog).findByTestId("oauth-client-error")).toHaveTextContent("Give at least one redirect URI.");
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("disabling confirms that every connection of the client stops; Cancel changes nothing; enabling needs no confirm", async () => {
    render(<OAuthClientsSection />);
    await chooseRowAction("ChatGPT", "Disable ChatGPT");
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(/Every connection this client holds/);
    expect(dialog).toHaveTextContent(/at its next request/);
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(false);

    await chooseRowAction("ChatGPT", "Disable ChatGPT");
    fireEvent.click(await screen.findByRole("button", { name: "Disable" }));
    await waitFor(() => expect(screen.getByTestId("oauth-client-status")).toHaveTextContent("Disabled"));
    const patch = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH")!;
    expect(String(patch[0])).toContain("/oc_1");
    expect(JSON.parse(String(patch[1].body))).toEqual({ enabled: false });
    expect(screen.getByTestId("oauth-clients-status")).toHaveTextContent("Every connection of it stops at the next request");

    await chooseRowAction("ChatGPT", "Enable ChatGPT");
    await waitFor(() => expect(screen.getByTestId("oauth-client-status")).toHaveTextContent("Enabled"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  const sent = (method: string) => fetchMock.mock.calls.filter(([, init]) => init?.method === method);
  const openEdit = async () => {
    await chooseRowAction("ChatGPT", "Edit ChatGPT");
    return screen.findByTestId("oauth-client-edit-dialog");
  };
  const uriFields = (dialog: HTMLElement) => within(dialog).getAllByRole("textbox", { name: /^Redirect URI \d+$/ }) as HTMLInputElement[];

  it("Edit opens a dialog filled with the client's name, redirect URIs and scopes", async () => {
    stored = [client({ redirect_uris: ["https://chat.example.test/cb", "https://chat.example.test/cb2"], allowed_scopes: ["architect", "mcp"] })];
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    expect((within(dialog).getByLabelText("Name") as HTMLInputElement).value).toBe("ChatGPT");
    expect(uriFields(dialog).map((f) => f.value)).toEqual(["https://chat.example.test/cb", "https://chat.example.test/cb2"]);
    expect(within(dialog).getByRole("checkbox", { name: /architect/ })).toBeChecked();
    expect(within(dialog).getByRole("checkbox", { name: /^mcp/ })).toBeChecked();
    expect(within(dialog).getByRole("checkbox", { name: /^manage/ })).not.toBeChecked();
  });

  it("adds, removes and edits redirect URIs; Save sends the whole new list and updates the row", async () => {
    stored = [client({ redirect_uris: ["https://chat.example.test/old", "https://chat.example.test/cb"] })];
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove redirect URI 1" }));
    expect(uriFields(dialog).map((f) => f.value)).toEqual(["https://chat.example.test/cb"]);
    fireEvent.click(within(dialog).getByRole("button", { name: "Add redirect URI" }));
    expect(uriFields(dialog)[1]).toHaveFocus();
    fireEvent.change(uriFields(dialog)[1], { target: { value: " https://chat.example.test/new " } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(screen.queryByTestId("oauth-client-edit-dialog")).toBeNull());
    const [patch] = sent("PATCH");
    expect(String(patch[0])).toContain("/oc_1");
    // Only what changed is sent: an untouched name or scope list cannot overwrite someone else's edit.
    expect(JSON.parse(String(patch[1].body))).toEqual({ redirect_uris: ["https://chat.example.test/cb", "https://chat.example.test/new"] });
    expect(screen.getByTestId("oauth-client-row")).toHaveTextContent("https://chat.example.test/new");
    expect(screen.getByTestId("oauth-clients-status")).toHaveTextContent("ChatGPT is saved.");
  });

  it("sends a new name and new scopes", async () => {
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Claude" } });
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /^mcp/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent("PATCH")).toHaveLength(1));
    expect(JSON.parse(String(sent("PATCH")[0][1].body))).toEqual({ name: "Claude", allowed_scopes: ["architect", "mcp"] });
    await waitFor(() => expect(screen.getByTestId("oauth-client-row")).toHaveTextContent("Claude"));
  });

  it("Save with nothing changed closes without a request, and Cancel changes nothing", async () => {
    render(<OAuthClientsSection />);
    fireEvent.click(within(await openEdit()).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.queryByTestId("oauth-client-edit-dialog")).toBeNull());
    const dialog = await openEdit();
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Dropped" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByTestId("oauth-client-edit-dialog")).toBeNull());
    expect(sent("PATCH")).toHaveLength(0);
  });

  it("shows the server's message at the field it refused and keeps what was typed", async () => {
    const message = "every redirect URI must be https (or loopback http when loopback is allowed), without a fragment";
    patchRefusal = json({ detail: [{ loc: ["body", "redirect_uris"], msg: message, type: "value_error" }] }, 422);
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    fireEvent.change(uriFields(dialog)[0], { target: { value: "http://chat.example.test/cb" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(message);
    expect(alert).toHaveAttribute("data-field", "redirect_uris");
    expect(uriFields(dialog)[0]).toHaveAttribute("aria-invalid", "true");
    expect(uriFields(dialog)[0]).toHaveAccessibleDescription(expect.stringContaining(message));
    expect(uriFields(dialog)[0].value).toBe("http://chat.example.test/cb");
  });

  it("asks for a name, a redirect URI and a scope before sending anything", async () => {
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "  " } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove redirect URI 1" }));
    fireEvent.click(within(dialog).getByRole("checkbox", { name: /architect/ }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    const shown = await within(dialog).findAllByTestId("oauth-client-edit-field-error");
    expect(shown.map((e) => [e.getAttribute("data-field"), e.textContent])).toEqual([
      ["name", "Give the client a name."],
      ["redirect_uris", "Give at least one redirect URI."],
      ["allowed_scopes", "Pick at least one scope."],
    ]);
    expect(sent("PATCH")).toHaveLength(0);
  });

  it("a client deleted meanwhile closes the dialog and reloads the list", async () => {
    render(<OAuthClientsSection />);
    const dialog = await openEdit();
    stored = [];
    patchRefusal = json({ detail: "not found", code: "not_found" }, 404);
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Late" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    expect(await screen.findByTestId("oauth-clients-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("oauth-client-edit-dialog")).toBeNull();
  });

  it("Delete says how many connections it ends and that disabling can be undone; Cancel deletes nothing", async () => {
    render(<OAuthClientsSection />);
    await screen.findByTestId("oauth-client-row");
    stored = [client({ active_connections: 3 })]; // the count is read again when the dialog opens
    await chooseRowAction("ChatGPT", "Delete ChatGPT");
    const dialog = await screen.findByRole("dialog");
    await waitFor(() => expect(dialog).toHaveTextContent("ends 3 active connections"));
    expect(dialog).toHaveTextContent(/cannot be undone/);
    expect(dialog).toHaveTextContent(/disable it instead/i);
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(sent("DELETE")).toHaveLength(0);

    await chooseRowAction("ChatGPT", "Delete ChatGPT");
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    expect(await screen.findByTestId("oauth-clients-empty")).toBeInTheDocument();
    expect(String(sent("DELETE")[0][0])).toContain("/oc_1");
    expect(screen.getByTestId("oauth-clients-status")).toHaveTextContent("ChatGPT is deleted.");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("searches name, client id, redirect URI and scope, and says when nothing matches", async () => {
    stored = [client(), client({ id: "oc_2", name: "Desk app", redirect_uris: ["https://desk.example.test/cb"], allowed_scopes: ["mcp"] })];
    render(<OAuthClientsSection />);
    await screen.findByText("Desk app");
    const search = screen.getByRole("searchbox", { name: "Search OAuth clients" });
    const ids = () => screen.queryAllByTestId("oauth-client-row").map((row) => row.getAttribute("data-client"));
    for (const [query, expected] of [["CHATGPT", ["oc_1"]], ["oc_2", ["oc_2"]], ["desk.example", ["oc_2"]], [" mcp ", ["oc_2"]]] as const) {
      fireEvent.change(search, { target: { value: query } });
      await waitFor(() => expect(ids()).toEqual(expected));
    }
    fireEvent.change(search, { target: { value: "nothing" } });
    expect(await screen.findByTestId("datalist-no-match")).toHaveTextContent("No client matches the search.");
    fireEvent.click(screen.getByRole("button", { name: "Clear search and show all rows" }));
    await waitFor(() => expect(ids()).toEqual(["oc_1", "oc_2"]));
  });

  it("when the API does not let the person in (403) the section says so instead of a list", async () => {
    listStatus = 403;
    render(<OAuthClientsSection />);
    expect(await screen.findByTestId("oauth-clients-error")).toHaveTextContent(/not allowed to manage OAuth clients/);
  });

  it("the edit and delete dialogs have no axe violations", async () => {
    render(<OAuthClientsSection />);
    await expectNoAxeViolations(await openEdit());
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByTestId("oauth-client-edit-dialog")).toBeNull());
    await chooseRowAction("ChatGPT", "Delete ChatGPT");
    await expectNoAxeViolations(await screen.findByRole("dialog"));
  }, AXE_TIMEOUT_MS);

  it("has no axe violations (list, form, secret view)", async () => {
    const { container } = render(<OAuthClientsSection />);
    await screen.findByTestId("oauth-client-row");
    await expectNoAxeViolations(container);
    fireEvent.click(screen.getByTestId("oauth-client-create"));
    const dialog = await screen.findByTestId("oauth-client-dialog");
    await expectNoAxeViolations(dialog);
    fireEvent.change(within(dialog).getByTestId("oauth-client-name"), { target: { value: "Server app" } });
    fireEvent.change(within(dialog).getByTestId("oauth-client-uris"), { target: { value: "https://app.example.test/cb" } });
    fireEvent.change(within(dialog).getByTestId("oauth-client-method"), { target: { value: "client_secret_basic" } });
    fireEvent.click(within(dialog).getByTestId("oauth-client-submit"));
    await screen.findByTestId("oauth-client-secret");
    await expectNoAxeViolations(screen.getByTestId("oauth-client-dialog"));
  }, AXE_TIMEOUT_MS);
});
