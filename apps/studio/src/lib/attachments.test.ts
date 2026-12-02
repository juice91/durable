import { describe, expect, it } from "vitest";
import { acceptFor, attachmentNotice, attachmentRefusal, type ModelCapabilities } from "@/lib/attachments";

const pdf = { name: "d.pdf", type: "application/pdf", size: 5 };
const png = { name: "a.png", type: "image/png", size: 5 };
const note = { name: "n.md", type: "", size: 5 };
const both: ModelCapabilities = { image: true, pdf: true, source: "static" };
const noPdf: ModelCapabilities = { image: true, pdf: false, source: "declared" };
const textOnly: ModelCapabilities = { image: false, pdf: false, source: "static" };
const unknown: ModelCapabilities = { image: false, pdf: false, source: "unknown" };

describe("acceptFor", () => {
  it("lists everything without capabilities (a free-typed model)", () => {
    for (const none of [undefined, null]) {
      const accept = acceptFor(none);
      expect(accept).toContain("application/pdf");
      expect(accept).toContain("image/png");
    }
  });

  it("leaves out the images when image is false, never PDF or the text types", () => {
    expect(acceptFor(noPdf)).toContain("application/pdf");
    expect(acceptFor(noPdf)).toContain("image/webp");
    const text = acceptFor(textOnly);
    expect(text).not.toContain("image/");
    for (const kept of ["application/pdf", "text/plain", "text/markdown", "text/csv", "application/json", ".md", ".csv", ".txt", ".json"]) {
      expect(text).toContain(kept);
    }
    expect(acceptFor(both)).toBe(acceptFor(null));
  });

});

describe("refusal and notice copy", () => {
  it("refuses an image the model does not take", () => {
    expect(attachmentRefusal(png, textOnly)).toBe("This model does not accept image files.");
    expect(attachmentNotice(png, textOnly)).toBeNull();
  });

  it("says how to enable a model whose image input is not known", () => {
    expect(attachmentRefusal(png, unknown)).toBe(
      "This model is not known to accept image files. Ask your operator to declare or probe it, or choose another model.",
    );
    expect(acceptFor(unknown)).not.toContain("image/");
  });

  it("dates a probe's no", () => {
    const probed: ModelCapabilities = { image: false, pdf: false, source: "probe", probed_at: "2026-12-01T08:30:00+00:00" };
    expect(attachmentRefusal(png, probed)).toBe("This model does not accept image files (probed 2026-12-01).");
    expect(attachmentRefusal(png, { ...probed, image: true })).toBeNull();
  });

  it("never refuses a PDF, and says when the model is sent its text", () => {
    for (const capabilities of [noPdf, textOnly, unknown]) {
      expect(attachmentRefusal(pdf, capabilities)).toBeNull();
      expect(attachmentNotice(pdf, capabilities)).toBe("This model is sent the PDF's text, not the file. Scanned pages cannot be read.");
    }
  });

  it("never refuses or warns about text, or with no capabilities, or when the model takes the file", () => {
    expect(attachmentRefusal(note, textOnly)).toBeNull();
    expect(attachmentNotice(note, unknown)).toBeNull();
    expect(attachmentRefusal(pdf, null)).toBeNull();
    expect(attachmentNotice(pdf, null)).toBeNull();
    expect(attachmentNotice(pdf, both)).toBeNull();
    expect(attachmentNotice(png, unknown)).toBeNull();
  });

  it("keeps the type and size rules first", () => {
    expect(attachmentRefusal({ name: "x.exe", type: "application/x-msdownload", size: 5 }, noPdf)).toMatch(/not a supported file type/);
    expect(attachmentRefusal({ ...pdf, size: 0 }, noPdf)).toBe("d.pdf is empty.");
  });
});
