import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { DateTime } from "./DateTime";

afterEach(cleanup);

const ISO = "2026-03-04T05:06:07Z";

describe("DateTime", () => {
  it("shows the date and the time to the minute on one line, with the full value in the title", () => {
    const { container } = render(<DateTime iso={ISO} />);
    const time = container.querySelector("time")!;
    expect(time.textContent).toBe(
      new Date(ISO).toLocaleString(undefined, { year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "2-digit" }),
    );
    expect(time.textContent).not.toContain(":07");
    expect(time).toHaveAttribute("title", new Date(ISO).toLocaleString());
    expect(time).toHaveAttribute("datetime", ISO);
    expect(time).toHaveClass("whitespace-nowrap");
  });

  it("shows the given word for no date, and a value that is not a date as it is", () => {
    expect(render(<DateTime iso={null} />).container.textContent).toBe("Never");
    expect(render(<DateTime iso={undefined} empty="—" />).container.textContent).toBe("—");
    expect(render(<DateTime iso="soon" />).container.textContent).toBe("soon");
  });
});
