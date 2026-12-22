import { useState } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import * as Popover from "@radix-ui/react-popover";
import { expect, it, vi } from "vitest";
import { Modal, ConfirmDialog } from "./Modal";
import { PopoverContent } from "./PopoverContent";
import { useDialogSession } from "@/hooks/useDialogSession";
import { DialogSurface } from "./DialogSurface";

function Nested() {
  const [parent, setParent] = useState(false);
  const [child, setChild] = useState(false);
  return <><button onClick={() => setParent(true)}>Open parent</button>
    <Modal open={parent} onClose={() => setParent(false)} title="Parent"><button onClick={() => setChild(true)}>Open child</button>
      <Modal open={child} onClose={() => setChild(false)} title="Child"><button>Child action</button></Modal>
    </Modal></>;
}
it("Escape closes only the top dialog and restores focus", async () => {
  const user = userEvent.setup();
  render(<Nested />);
  await user.click(screen.getByText("Open parent"));
  await user.click(screen.getByText("Open child"));
  expect(screen.getByRole("dialog", { name: "Child" })).toBeTruthy();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog", { name: "Child" })).toBeNull();
  expect(screen.getByRole("dialog", { name: "Parent" })).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(screen.getByText("Open child")));
  await user.keyboard("{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(screen.getByText("Open parent")));
});
it("dismisses the newly focused dialog even before its parent releases the escape listener", async () => {
  const user = userEvent.setup();
  const parent = vi.fn();
  const child = vi.fn();
  function Host() {
    const [open, setOpen] = useState(false);
    return <Modal open title="Parent" onClose={parent}>
      <button onClick={() => setOpen(true)}>Preview</button>
      <DialogSurface open={open} title="Child" onClose={child}>
        <button onFocus={(event) => event.currentTarget.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }),
        )}>Zoom</button>
      </DialogSurface>
    </Modal>;
  }
  render(<Host />);
  await user.click(screen.getByRole("button", { name: "Preview" }));
  await screen.findByRole("button", { name: "Zoom" });
  expect(child).toHaveBeenCalledOnce();
  expect(parent).not.toHaveBeenCalled();
});

it("does not dismiss the editor when Escape closes help with focus still on the trigger", async () => {
  const user = userEvent.setup();
  const close = vi.fn();
  render(<Modal open title="Editor" onClose={close}>
    <Popover.Root>
      <Popover.Trigger>Help</Popover.Trigger>
      <PopoverContent aria-label="Details" onOpenAutoFocus={(event) => event.preventDefault()}>Instructions</PopoverContent>
    </Popover.Root>
  </Modal>);
  const trigger = screen.getByRole("button", { name: "Help" });
  await user.click(trigger);
  await screen.findByRole("dialog", { name: "Details" });
  expect(document.activeElement).toBe(trigger);
  await user.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Details" })).toBeNull());
  expect(close).not.toHaveBeenCalled();
  await user.keyboard("{Escape}");
  expect(close).toHaveBeenCalledOnce();
});

it("cannot dismiss an in-flight confirmation", async () => {
  let closed = false;
  const user = userEvent.setup();
  render(<ConfirmDialog open title="Delete" loading onClose={() => { closed = true; }} onConfirm={() => {}} />);
  await user.keyboard("{Escape}");
  expect(closed).toBe(false);
  expect(screen.getByRole("dialog", { name: "Delete" })).toBeTruthy();
});

function Editor({ onClose }: { onClose: () => void }) {
  const session = useDialogSession(onClose);
  const [value, setValue] = useState("");
  return <Modal {...session.surfaceProps} onClose={session.close} title="Editor">
    <input aria-label="Draft" value={value} onChange={(event) => setValue(event.target.value)} />
  </Modal>;
}

it("ends a mounted dialog session after focus restoration and resets its next draft", async () => {
  const user = userEvent.setup();
  const focusAtClose: Element[] = [];
  function Host() {
    const [open, setOpen] = useState(false);
    return <><button onClick={() => setOpen(true)}>Edit</button>{open && <Editor onClose={() => {
      if (document.activeElement) focusAtClose.push(document.activeElement);
      setOpen(false);
    }} />}</>;
  }
  render(<Host />);
  const trigger = screen.getByText("Edit");
  await user.click(trigger);
  await user.type(screen.getByLabelText("Draft"), "Unsaved text");
  await user.keyboard("{Escape}");
  await waitFor(() => expect(focusAtClose).toEqual([trigger]));
  await user.click(trigger);
  expect((screen.getByLabelText("Draft") as HTMLInputElement).value).toBe("");
});
