// Keyboard shortcuts for a page, for working through jobs without the mouse.

import { useEffect, useRef } from "react";

// Typing in a box keeps its keys; a tick box or button doesn't take letters.
export const isTyping = (target: EventTarget | null) =>
  target instanceof HTMLElement &&
  ((target instanceof HTMLInputElement && !["checkbox", "radio"].includes(target.type)) ||
    ["TEXTAREA", "SELECT"].includes(target.tagName) ||
    target.isContentEditable);

/** Call *handler* on every key press on the page. The latest handler is kept in
 * a ref, so it never sees stale state. */
export function useKeys(handler: (e: KeyboardEvent) => void): void {
  const onKey = useRef(handler);
  onKey.current = handler;
  useEffect(() => {
    const listener = (e: KeyboardEvent) => onKey.current(e);
    window.addEventListener("keydown", listener);
    return () => window.removeEventListener("keydown", listener);
  }, []);
}
