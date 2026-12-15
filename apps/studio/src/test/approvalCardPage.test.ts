/**
 * The approval card a chat product shows (MCP Apps), a page of the API that only Studio's vitest can run. The test is
 * the host: it puts the page in a frame, records what the page posts to its parent and answers as a chat product would.
 */
import { readFileSync } from "node:fs";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";

const PAGE = readFileSync(
  path.resolve(__dirname, "../../../api/src/eap_api/mcp_control/approval_card.html"),
  "utf-8",
);

const APPROVED = "I approved the request on the card. Check the run and go on.";
const DENIED = "I denied the request on the card. Check the run and go on.";

const ITEM = {
  run_id: "r1",
  kind: "tool",
  key: "c1",
  text: "Publish the agent Poster",
  can_approve: true,
  card_hash: "h1",
  studio_url: "https://studio.example.test/approvals?approval=r1%3Ac1",
};

type Message = { jsonrpc: string; id?: number; method?: string; params?: any };

function openCard() {
  const frame = document.body.appendChild(document.createElement("iframe"));
  const view = frame.contentWindow as unknown as Window & typeof globalThis;
  const host = view.parent;
  const sent: Message[] = [];
  vi.spyOn(host, "postMessage").mockImplementation((message: any) => {
    sent.push(message);
  });
  view.document.open();
  view.document.write(PAGE);
  view.document.close();

  const receive = (data: object, source: Window = host) =>
    view.dispatchEvent(new view.MessageEvent("message", { data: { jsonrpc: "2.0", ...data }, source }));
  const requests = (method: string) => sent.filter((m) => m.method === method);
  const answer = (method: string, reply: object) => {
    const asked = requests(method);
    receive({ id: asked[asked.length - 1].id, ...reply });
  };
  const buttons = () => Array.from(view.document.querySelectorAll("button"));
  const card = {
    view,
    receive,
    requests,
    answer,
    text: () => view.document.querySelector("main")?.textContent ?? "",
    names: () => buttons().map((b) => b.textContent),
    press: (name: string) => {
      const button = buttons().find((b) => b.textContent === name);
      if (!button) throw new Error(`no button ${name}`);
      button.click();
    },
    result: (params: object) => receive({ method: "ui/notifications/tool-result", params }),
    draw: (...items: object[]) => card.result({ content: [], structuredContent: { items } }),
  };
  answer("ui/initialize", { result: {} });
  return card;
}

const sentText = (card: ReturnType<typeof openCard>) => card.requests("ui/message").map((m) => m.params);
const said = (text: string) => [{ role: "user", content: [{ type: "text", text }] }];
const DECIDED = { result: { content: [], structuredContent: { decision: "approved" } } };

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

describe("the approval card page", () => {
  it("shakes hands with the host", () => {
    const card = openCard();
    expect(card.requests("ui/initialize")[0].params).toEqual({
      protocolVersion: "2026-01-26",
      appInfo: { name: "approval-card", version: "1" },
      appCapabilities: {},
    });
    expect(card.requests("ui/notifications/initialized")).toHaveLength(1);
  });

  it("draws an item and approves it", () => {
    const card = openCard();
    card.draw(ITEM);
    expect(card.text()).toContain("Publish the agent Poster");

    card.press("Approve");
    expect(card.requests("tools/call").map((m) => m.params)).toEqual([
      {
        name: "approvals.decide",
        arguments: { run_id: "r1", kind: "tool", key: "c1", decision: "approve", card_hash: "h1" },
      },
    ]);

    card.answer("tools/call", DECIDED);
    expect(card.names()).not.toContain("Approve");
    expect(card.names()).not.toContain("Deny");
    expect(card.view.document.querySelector('[role="status"]')?.textContent).toBe("Approved");
    expect(sentText(card)).toEqual(said(APPROVED));
  });

  it("denies without the hash", () => {
    const card = openCard();
    card.draw(ITEM);
    card.press("Deny");
    expect(card.requests("tools/call")[0].params.arguments).toEqual({
      run_id: "r1",
      kind: "tool",
      key: "c1",
      decision: "deny",
    });
    card.answer("tools/call", DECIDED);
    expect(card.text()).toContain("Denied");
    expect(sentText(card)).toEqual(said(DENIED));
  });

  it("offers no Approve when can_approve is false", () => {
    const card = openCard();
    card.draw({ ...ITEM, can_approve: false });
    expect(card.names()).toEqual(["Deny", "Open in Studio"]);
  });

  it("opens Studio", () => {
    const card = openCard();
    card.draw(ITEM);
    card.press("Open in Studio");
    expect(card.requests("ui/open-link").map((m) => m.params)).toEqual([{ url: ITEM.studio_url }]);
  });

  it("shows a refusal in the service's words", () => {
    const card = openCard();
    card.draw(ITEM);
    card.press("Approve");
    const error = { code: "tier3_needs_person", message: "Open it in Studio: https://s/x" };
    card.answer("tools/call", { result: { isError: true, content: [], structuredContent: { error } } });
    expect(card.text()).toContain("Open it in Studio: https://s/x");
    expect(card.names()).toEqual(["Open in Studio"]);
    expect(sentText(card)).toEqual([]);
  });

  it("keeps the buttons when the call did not get through", () => {
    const card = openCard();
    card.draw(ITEM);
    card.press("Approve");
    card.answer("tools/call", { error: { code: -32000, message: "gone" } });
    expect(card.text()).toContain("The decision was not sent. Try again.");
    card.press("Approve");
    expect(card.requests("tools/call")).toHaveLength(2);
    expect(sentText(card)).toEqual([]);
  });

  it("sends one decision for a double click", () => {
    const card = openCard();
    card.draw(ITEM);
    card.press("Approve");
    card.press("Approve");
    card.press("Deny");
    expect(card.requests("tools/call")).toHaveLength(1);
  });

  it("draws the text form of a result", () => {
    const card = openCard();
    card.result({ content: [{ type: "text", text: JSON.stringify({ items: [ITEM] }) }] });
    expect(card.text()).toContain("Publish the agent Poster");
    expect(card.names()).toContain("Approve");
  });

  it("treats markup as text", () => {
    const card = openCard();
    card.draw({ ...ITEM, text: "<img src=x onerror=alert(1)>" });
    expect(card.text()).toContain("<img src=x onerror=alert(1)>");
    expect(card.view.document.querySelector("img")).toBeNull();
  });

  it("says when nothing waits, or the tool failed", () => {
    const card = openCard();
    card.draw();
    expect(card.text()).toContain("Nothing is waiting for approval.");
    card.result({
      isError: true,
      content: [],
      structuredContent: { error: { code: "not_found", message: "Run not found" } },
    });
    expect(card.text()).toContain("Run not found");
    expect(card.text()).not.toContain("Nothing is waiting");
  });

  it("ignores messages from another window", () => {
    const card = openCard();
    card.receive(
      { method: "ui/notifications/tool-result", params: { content: [], structuredContent: { items: [ITEM] } } },
      card.view,
    );
    expect(card.text()).not.toContain("Publish the agent Poster");
    expect(card.names()).toEqual([]);
  });

  it("names no outside address", () => {
    for (const outside of ["http://", "https://", "src=", "@import"]) expect(PAGE).not.toContain(outside);
  });
});
