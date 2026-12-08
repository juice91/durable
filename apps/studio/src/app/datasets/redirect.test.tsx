import { beforeEach, describe, expect, it, vi } from "vitest";

// Next's permanentRedirect throws NEXT_REDIRECT; the stub records its target (and the 308 it stands for).
// A plain function, not vi.fn(impl): the Studio vitest config resets mocks between tests.
const redirects = vi.hoisted(() => [] as string[]);
vi.mock("next/navigation", () => ({
  permanentRedirect: (to: string) => {
    redirects.push(to);
    throw new Error(`NEXT_REDIRECT:${to}`);
  },
  redirect: () => {
    throw new Error("a temporary redirect was used");
  },
}));

import DatasetsRedirect from "./page";
import DatasetRedirect from "./[id]/page";

/** What the page sends the browser to. */
async function target(run: () => Promise<unknown>): Promise<string> {
  await expect(run()).rejects.toThrow(/^NEXT_REDIRECT:/);
  return redirects.at(-1)!;
}

beforeEach(() => {
  redirects.length = 0;
});

describe("/datasets redirects to /test-suites (permanently)", () => {
  it("/datasets goes to /test-suites", async () => {
    expect(await target(() => DatasetsRedirect({ searchParams: Promise.resolve({}) }))).toBe("/test-suites");
  });

  it("/datasets keeps the query string", async () => {
    expect(await target(() => DatasetsRedirect({ searchParams: Promise.resolve({ q: "refund", tag: ["a", "b"] }) }))).toBe(
      "/test-suites?q=refund&tag=a&tag=b",
    );
  });

  it("/datasets/<id> goes to /test-suites/<id>", async () => {
    const run = () => DatasetRedirect({ params: Promise.resolve({ id: "s1" }), searchParams: Promise.resolve({}) });
    expect(await target(run)).toBe("/test-suites/s1");
  });

  it("/datasets/<id> keeps the query string and encodes an id that needs it", async () => {
    const run = () =>
      DatasetRedirect({ params: Promise.resolve({ id: "a b/c" }), searchParams: Promise.resolve({ suite: "x", run: "r1" }) });
    expect(await target(run)).toBe("/test-suites/a%20b%2Fc?suite=x&run=r1");
  });

  it("/datasets/<id> with an id no path can carry goes to the list", async () => {
    const run = () => DatasetRedirect({ params: Promise.resolve({ id: ".." }), searchParams: Promise.resolve({}) });
    expect(await target(run)).toBe("/test-suites");
  });
});
