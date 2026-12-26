import { fireEvent, screen } from "@testing-library/react";

/** Opens a list row's "⋯" menu and returns it. */
export async function openRowMenu(name: string): Promise<HTMLElement> {
  const trigger = await screen.findByRole("button", { name: `Actions for ${name}` });
  trigger.focus(); // a keyboard open: a dialog the item opens returns focus here
  fireEvent.keyDown(trigger, { key: "Enter" });
  return screen.findByRole("menu");
}

/** Opens the row's menu and picks an item by its accessible name. */
export async function chooseRowAction(name: string, action: string): Promise<void> {
  await openRowMenu(name);
  fireEvent.click(screen.getByRole("menuitem", { name: action }));
}
