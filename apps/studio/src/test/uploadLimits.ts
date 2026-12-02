// The upload caps a default deployment answers (GET /knowledge-upload-limits), and the wait until the upload Sheet
// has read them: before that it refuses no file for its size.
import { waitFor, within } from "@testing-library/react";
import { DEFAULT_UPLOAD_CAPS } from "@/lib/knowledge";

export const DEFAULT_UPLOAD_LIMITS = {
  text_bytes: DEFAULT_UPLOAD_CAPS.text,
  structured_bytes: DEFAULT_UPLOAD_CAPS.structured,
  binary_bytes: DEFAULT_UPLOAD_CAPS.binary,
};

export async function uploadCapsRead(sheet: HTMLElement): Promise<void> {
  await waitFor(() => {
    if (!within(sheet).getByTestId("knowledge-upload-formats").textContent?.includes("up to")) throw new Error("the upload caps are not shown yet");
  });
}
