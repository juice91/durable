import React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const putSecret = vi.hoisted(() => vi.fn());
vi.mock("@/lib/secrets", async (importOriginal) => ({ ...(await importOriginal<object>()), putSecret }));

import { ApiError } from "@/lib/api";
import { SecretPicker } from "./SecretPicker";

afterEach(() => {
  cleanup();
  putSecret.mockReset();
});

describe("SecretPicker", () => {
  it("only creates: a taken name is said and nothing is chosen", async () => {
    putSecret.mockRejectedValue(Object.assign(new ApiError(409, "A secret with that name already exists."), { apiCode: "secret_name_taken" }));
    const onChange = vi.fn();
    render(<SecretPicker label="Client secret" names={[]} value="" onChange={onChange} onCreated={vi.fn()} />);
    fireEvent.change(screen.getByLabelText("Client secret"), { target: { value: "__new__" } });
    fireEvent.change(screen.getByLabelText("New secret name"), { target: { value: "taken" } });
    fireEvent.change(screen.getByLabelText("New secret value"), { target: { value: "fake-value-0001" } });
    fireEvent.click(screen.getByRole("button", { name: "Save secret" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A secret with that name already exists.");
    await waitFor(() => expect(putSecret).toHaveBeenCalledWith("taken", "fake-value-0001", undefined, { createOnly: true }));
    expect(onChange).not.toHaveBeenCalled();
  });
});
