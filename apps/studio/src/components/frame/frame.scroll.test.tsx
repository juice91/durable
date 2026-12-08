/**
 * Guard for "the whole app frame scrolls up and leaves an empty band below it" (seen at the end of
 * /metrics). `sr-only` and other `position: absolute` elements escape an `overflow: auto` box that
 * is not positioned: their containing block is then outside it, so it neither clips nor scrolls
 * them, and one lying below the fold makes the document scrollable. jsdom has no layout, so this
 * pins the classes that make each frame scroll container a containing block.
 */
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import fs from "node:fs";
import path from "node:path";
import React from "react";

vi.mock("next/navigation", () => ({
  usePathname: vi.fn(() => "/metrics"),
  useRouter: vi.fn(() => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn() })),
  useSearchParams: vi.fn(() => new URLSearchParams()),
}));

import { FrameHarness, mockMatchMedia, setWindowWidth, TEST_WIDE_WIDTH, type MatchMediaControl } from "./frameTesting";
import { SidePanel } from "./SidePanel";

let media: MatchMediaControl;
let restoreWidth: () => void;

beforeEach(() => {
  window.localStorage.clear();
  restoreWidth = setWindowWidth(TEST_WIDE_WIDTH);
  media = mockMatchMedia(true);
});

afterEach(() => {
  media.restore();
  restoreWidth();
});

const classes = (element: Element) => Array.from(element.classList);

describe("the frame never scrolls with the document", () => {
  test("every frame scroll container is positioned, so it clips its absolute descendants", () => {
    render(
      <FrameHarness>
        <SidePanel title="Config" defaultOpen>
          <p>Panel body</p>
        </SidePanel>
      </FrameHarness>,
    );
    const containers = [
      screen.getByTestId("main-card"),
      screen.getByTestId("side-panel-body"),
      within(screen.getByTestId("sidebar")).getByRole("navigation", { name: "Main" }),
    ];
    for (const container of containers) {
      expect(classes(container)).toContain("relative");
      expect(classes(container).some((name) => /^overflow-(y-)?auto$/.test(name))).toBe(true);
    }
  });

  test("the shell contains and clips whatever lies outside those containers, without being scrollable", () => {
    render(<FrameHarness />);
    // `overflow-clip`, not `overflow-hidden`: a hidden box can still be scrolled by `scrollIntoView`
    // or focus, which would move the frame just the same.
    expect(classes(screen.getByTestId("app-shell"))).toEqual(expect.arrayContaining(["relative", "overflow-clip"]));
  });

  // Full-height scrollers inside the main card: unpositioned, their absolute descendants would
  // stretch the main card and scroll its content into the same empty band.
  test.each([
    "components/agentPage/ChatPane.tsx",
    "components/agentPage/AgentLayout.tsx",
    "components/chat/ConversationRail.tsx",
    "components/workflows/TimelineDock.tsx",
  ])("the pane scrollers in %s are positioned too", (file) => {
    const source = fs.readFileSync(path.resolve(__dirname, "../..", file), "utf8");
    const scrollers = [...source.matchAll(/"[^"\n]*"/g)]
      .map(([literal]) => literal.slice(1, -1).split(/\s+/))
      .filter((names) => names.includes("flex-1") && names.includes("overflow-y-auto"));
    expect(scrollers.length).toBeGreaterThan(0);
    for (const names of scrollers) expect(names).toContain("relative");
  });
});
