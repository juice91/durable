import React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ search: "", push: vi.fn(), redirect: vi.fn() }));
vi.mock("next/navigation", () => ({
  usePathname: () => "/settings",
  useParams: () => ({}),
  useRouter: () => ({ push: nav.push, replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(nav.search),
  redirect: (url: string) => nav.redirect(url),
}));
// Without an app router a click on next/link would be a real jsdom navigation; this records it as the router's push.
vi.mock("next/link", () => ({
  default: ({ href, scroll, children, ...rest }: React.AnchorHTMLAttributes<HTMLAnchorElement> & { href: string; scroll?: boolean }) => (
    <a href={href} {...rest} onClick={(event) => { event.preventDefault(); nav.push(href, { scroll }); }}>
      {children}
    </a>
  ),
}));
vi.mock("./SecretsSection", () => ({ SecretsSection: () => <section data-testid="secrets-stub"><h2>Secrets</h2></section> }));
vi.mock("./ConnectionsSection", () => ({ ConnectionsSection: () => <section data-testid="connections-stub"><h2>Connections</h2></section> }));
vi.mock("@/components/apiKeys/ApiKeysSection", () => ({ ApiKeysSection: () => <section data-testid="api-keys-stub"><h2>API keys</h2></section> }));
vi.mock("./ProvidersSettings", () => ({ ProvidersSettings: () => <div data-testid="providers-settings" /> }));

import SettingsPage from "@/app/settings/page";
import ProvidersRedirect from "@/app/settings/providers/page";
import { FrameHarness, mockMatchMedia, type MatchMediaControl } from "@/components/frame/frameTesting";
import { resetCapabilitiesForTests } from "@/lib/iam";
import { routes } from "@/lib/routes";
import { SETTINGS_TABS } from "@/lib/routes/settings";

let media: MatchMediaControl;
beforeEach(() => {
  media = mockMatchMedia(true);
  nav.search = "";
  nav.push.mockClear();
  nav.redirect.mockClear();
  resetCapabilitiesForTests();
});
afterEach(() => {
  cleanup();
  media.restore();
  vi.unstubAllGlobals();
});

const page = () => render(<FrameHarness><SettingsPage /></FrameHarness>);

const sectionNav = () => screen.getByRole("navigation", { name: "Settings sections" });
const entry = (name: string) => within(sectionNav()).getByRole("link", { name });
const findEntry = async (name: string) => within(sectionNav()).findByRole("link", { name });
const current = () => within(sectionNav()).getAllByRole("link").filter((link) => link.getAttribute("aria-current") === "page");
/** The nav as read: each group's heading and the entries of the list that heading names. */
const groupTitle = (name: string) => within(sectionNav()).getByText(name);
const grouped = () =>
  within(sectionNav())
    .getAllByRole("list")
    .map((list) => [
      document.getElementById(list.getAttribute("aria-labelledby") ?? "")?.textContent,
      within(list).getAllByRole("link").map((link) => link.textContent),
    ]);

/** An API that lets this person see every section: members, audit and the platform's OAuth clients. */
const everything = (oauthStatus = 200) =>
  vi.stubGlobal("fetch", vi.fn(async (input: unknown) => {
    const url = String(input);
    if (url.includes("/platform/oauth-clients")) {
      return new Response(JSON.stringify(oauthStatus === 200 ? { items: [] } : { detail: "no", code: "forbidden" }), { status: oauthStatus });
    }
    if (url.includes("/iam/capabilities")) {
      return new Response(JSON.stringify({
        mode: "production", identity: [], policy: { name: "p", transitional: false, features: [] }, membership: { name: "zitadel", mutable: true },
        me: { subject: "a@b.co", email: "a@b.co", tenant_id: "acme", kind: "user", roles: [], provider: "zitadel" }, actions: ["tenant.manage_members", "tenant.read_audit"],
      }), { status: 200, headers: { "Content-Type": "application/json" } });
    }
    return new Response("{}", { status: 404 });
  }));

describe("Settings sections", () => {
  it("lists every section a person may see, grouped, with every route tab in exactly one group", async () => {
    everything();
    page();
    await findEntry("OAuth clients");
    await findEntry("Members");
    await findEntry("Audit");
    expect(grouped()).toEqual([
      ["Personal", ["Profile", "Appearance", "Chat", "Shortcuts"]],
      ["Workspace", ["Providers", "Secrets", "Connections", "API keys", "Members", "Audit"]],
      ["Platform", ["OAuth clients"]],
      ["This browser", ["Browser data", "About"]],
    ]);
    const links = within(sectionNav()).getAllByRole("link");
    expect(links.map((link) => link.getAttribute("data-testid")).sort()).toEqual(SETTINGS_TABS.map((id) => `settings-tab-${id}`).sort());
    for (const id of SETTINGS_TABS) expect(screen.getByTestId(`settings-tab-${id}`)).toHaveAttribute("href", routes.settingsTab(id));
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
  });

  it("shows one h1 and Appearance as the current section by default, and no empty group", async () => {
    page();
    await findEntry("Audit"); // there once the capabilities answer (or cannot be read)
    expect(grouped().map(([title]) => title)).toEqual(["Personal", "Workspace", "This browser"]);
    expect(screen.getAllByRole("heading", { level: 1 })).toHaveLength(1);
    expect(current()).toEqual([entry("Appearance")]);
    expect(screen.getByTestId("settings-appearance")).toBeInTheDocument();
    expect(screen.queryByTestId("settings-about")).not.toBeInTheDocument();
  });

  it("styles group titles as headings, not links, and keeps aria-current on the selected link", async () => {
    page();
    await findEntry("Audit");
    for (const [title] of grouped()) {
      const el = groupTitle(title as string);
      expect(el.closest("a")).toBeNull();
      expect(el).not.toHaveAttribute("tabindex");
      // The same heading style as the conversation rail's group heading.
      expect(el).toHaveClass("text-caption", "font-semibold", "uppercase", "tracking-wide", "text-muted-foreground");
    }
    expect(entry("Profile")).not.toHaveClass("uppercase");
    expect(entry("Profile")).toHaveClass("text-foreground");
    expect(current()).toEqual([entry("Appearance")]);
  });

  it.each([
    ["shortcuts", "settings-shortcuts"],
    ["providers", "settings-providers"],
    ["secrets", "secrets-stub"],
    ["connections", "connections-stub"],
    ["api-keys", "api-keys-stub"],
    ["browser-data", "settings-browser-data"],
    ["about", "settings-about"],
    ["chat", "settings-chat"],
  ])("?tab=%s marks that entry current and shows only its section", (tab, testId) => {
    nav.search = `tab=${tab}`;
    page();
    expect(screen.getByTestId(testId)).toBeInTheDocument();
    expect(current()).toEqual([screen.getByTestId(`settings-tab-${tab}`)]);
    expect(screen.queryByTestId("settings-appearance")).not.toBeInTheDocument();
  });

  it("an unknown ?tab= falls back to Appearance", () => {
    nav.search = "tab=nope";
    page();
    expect(current()).toEqual([entry("Appearance")]);
  });

  it("hides Apps and Connected accounts, and ?tab=apps opens Appearance like any unknown tab", async () => {
    everything();
    nav.search = "tab=apps";
    page();
    await findEntry("Audit");
    expect(within(sectionNav()).queryByText("Apps")).toBeNull();
    expect(within(sectionNav()).queryByText("Connected accounts")).toBeNull();
    expect(screen.queryByTestId("settings-apps")).toBeNull();
    expect(screen.queryByTestId("settings-connected-accounts")).toBeNull();
    expect(current()).toEqual([entry("Appearance")]);
  });

  it("choosing a section pushes its URL without scrolling, so back returns to the previous one", () => {
    page();
    fireEvent.click(entry("Secrets"));
    expect(nav.push).toHaveBeenCalledWith("/settings?tab=secrets", { scroll: false });
  });

  it("the route helpers name the tabs", () => {
    expect(SETTINGS_TABS).toHaveLength(13);
    expect(routes.settingsApps()).toBe("/settings?tab=apps");
    expect(routes.settingsTab("connections")).toBe("/settings?tab=connections");
    expect(routes.settingsProviders()).toBe("/settings?tab=providers");
    expect(routes.settingsApiKeys()).toBe("/settings?tab=api-keys");
    expect(routes.settingsOAuthClients()).toBe("/settings?tab=oauth-clients");
    expect(routes.connectApprove()).toBe("/connect/approve");
  });

  it("OAuth clients, and its group, are there only when the API lets this person list the platform's clients", async () => {
    everything(403);
    const first = page();
    await findEntry("Audit");
    expect(within(sectionNav()).queryByRole("link", { name: "OAuth clients" })).toBeNull();
    expect(within(sectionNav()).queryByText("Platform")).toBeNull();
    first.unmount();
    everything(200);
    page();
    expect(await findEntry("OAuth clients")).toBeInTheDocument();
    expect(within(sectionNav()).getByText("Platform")).toBeInTheDocument();
  });

  it("/settings/providers redirects to the Providers tab", () => {
    ProvidersRedirect();
    expect(nav.redirect).toHaveBeenCalledWith("/settings?tab=providers");
  });
});
