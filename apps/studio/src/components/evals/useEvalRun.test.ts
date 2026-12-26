import { describe, expect, it } from "vitest";
import { snapshotCaseCount } from "./useEvalRun";

describe("snapshotCaseCount", () => {
  it("counts the results a run will record: cases times trials, one trial when the snapshot leaves it out", () => {
    expect(snapshotCaseCount(JSON.stringify({ cases: [{}, {}, {}] }))).toBe(3);
    expect(snapshotCaseCount(JSON.stringify({ cases: [{}, {}, {}], trials: 4 }))).toBe(12);
    expect(snapshotCaseCount(JSON.stringify({ cases: [{}], trials: "x" }))).toBe(1);
  });

  it("is null for text it cannot read", () => {
    expect(snapshotCaseCount(null)).toBeNull();
    expect(snapshotCaseCount("not json")).toBeNull();
    expect(snapshotCaseCount(JSON.stringify({ trials: 3 }))).toBeNull();
  });
});
