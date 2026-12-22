import React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DataList, ListSearch, type DataListColumn } from "./DataList";

interface Row {
  id: string;
  name: string;
}

const rows: Row[] = [
  { id: "1", name: "Alpha" },
  { id: "2", name: "Beta" },
];
const columns: DataListColumn<Row>[] = [{ id: "name", header: "Name", cell: (row) => row.name }];
const base = { label: "Things", columns, getRowId: (row: Row) => row.id };
const filterRow = (row: Row, query: string) => row.name.toLowerCase().includes(query.toLowerCase());
const type = (value: string) => fireEvent.change(screen.getByRole("searchbox"), { target: { value } });

afterEach(cleanup);

describe("DataList for a section's list", () => {
  it("adds row attributes and a detail line under the row that asks for one", () => {
    render(<DataList {...base} rows={rows} getRowProps={(row) => ({ "data-thing": row.name })} renderRowDetail={(row) => (row.id === "2" ? <span>More of Beta</span> : null)} />);
    const beta = document.querySelector('tr[data-thing="Beta"]') as HTMLElement;
    expect(beta.nextElementSibling?.textContent).toBe("More of Beta");
    expect(document.querySelector('tr[data-thing="Alpha"]')?.nextElementSibling).toBe(beta);
  });

  it("calls a list narrowed to nothing by the toolbar a no-match, not empty", () => {
    render(<DataList {...base} rows={[]} filtered noMatchText="No thing matches the filter." empty={{ title: "No things" }} />);
    expect(screen.getByTestId("datalist-no-match").textContent).toContain("No thing matches the filter.");
    expect(screen.queryByText("No things")).toBeNull();
  });

  it("takes its own test ids for the empty and error states", () => {
    const { rerender } = render(<DataList {...base} rows={[]} empty={{ title: "No things", testId: "things-empty" }} />);
    expect(screen.getByTestId("things-empty")).toBeTruthy();
    rerender(<DataList {...base} rows={[]} error="Could not load things" errorTestId="things-error" />);
    expect(screen.getByTestId("things-error").textContent).toContain("Could not load things");
  });

  it("keeps the query in the box when the box is taken away and comes back", async () => {
    const view = (placeholder: string | undefined, list: Row[]) => <DataList {...base} rows={list} searchPlaceholder={placeholder} filterRow={filterRow} />;
    const { rerender } = render(view("Search by name", rows));
    type("bet");
    await waitFor(() => expect(screen.queryByText("Alpha")).toBeNull());
    rerender(view(undefined, []));
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.getByTestId("datalist-empty")).toBeTruthy();
    rerender(view("Search by name", rows));
    expect(screen.getByRole("searchbox")).toHaveProperty("value", "bet");
    expect(screen.queryByText("Alpha")).toBeNull();
  });
});

describe("ListSearch", () => {
  it("reports the query once it rests, and Escape clears it at once", async () => {
    const onQueryChange = vi.fn();
    render(<ListSearch label="Search things" placeholder="Search by name" onQueryChange={onQueryChange} />);
    type("al");
    expect(onQueryChange).not.toHaveBeenCalled();
    await waitFor(() => expect(onQueryChange).toHaveBeenCalledWith("al"));
    fireEvent.keyDown(screen.getByRole("searchbox"), { key: "Escape" });
    expect(onQueryChange).toHaveBeenLastCalledWith("");
  });

  it("is focused by / unless told not to be", async () => {
    render(<ListSearch label="Search things" placeholder="Search by name" onQueryChange={() => undefined} />);
    await act(async () => {}); // the shortcut listener attaches in an effect
    fireEvent.keyDown(document.body, { key: "/" });
    expect(document.activeElement).toBe(screen.getByRole("searchbox"));
  });
});
