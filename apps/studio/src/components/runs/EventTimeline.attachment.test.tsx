import { describe, it, expect } from "vitest";
import React from "react";
import "@testing-library/jest-dom";
import { render, screen } from "@testing-library/react";
import { EventTimeline } from "./EventTimeline";
import { type RunEvent } from "@/lib/runs";

const converted = (seq: number, data: RunEvent["data"]): RunEvent => ({
  seq, type: "attachment_text", data, ts: "2026-12-01T00:00:00Z",
});

describe("EventTimeline attachment_text", () => {
  it("says what the model was sent, with the pages, and a scan or an unreadable file", () => {
    render(
      <EventTimeline
        currentPartialText={{}}
        events={[
          converted(1, { attachment_id: "a", status: "extracted", reason: null, pages: 12, pages_read: 12, chars: 3400, truncated: false }),
          converted(2, { attachment_id: "b", status: "extracted", reason: null, pages: 300, pages_read: 200, chars: 100000, truncated: true }),
          converted(3, { attachment_id: "c", status: "no_text", reason: "no_text_layer", pages: null, pages_read: null, chars: 0, truncated: false }),
          converted(4, { attachment_id: "d", status: "unreadable", reason: "document_encrypted", pages: null, pages_read: null, chars: 0, truncated: false }),
        ]}
      />,
    );
    const [whole, cut, scan, locked] = screen.getAllByTestId("event-attachment-text");
    expect(whole).toHaveTextContent("PDF sent as text");
    expect(whole).toHaveTextContent("12 of 12 pages, 3400 characters");
    expect(whole).not.toHaveTextContent("cut");
    expect(cut).toHaveTextContent("200 of 300 pages, 100000 characters, cut");
    expect(scan).toHaveTextContent("No text in the PDF");
    expect(scan).toHaveTextContent("no text layer");
    expect(locked).toHaveTextContent("PDF not read");
    expect(locked).toHaveTextContent("document encrypted");
  });
});
