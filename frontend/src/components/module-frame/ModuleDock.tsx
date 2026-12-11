import { X } from "lucide-react";
import { useEffect, useId, useRef, type ReactNode, type RefObject } from "react";
import "./module-frame.css";

export type ModuleDockTab = {
  id: string;
  label: string;
  /** Optional leading icon in the dock title. */
  icon?: ReactNode;
  content: ReactNode;
  /** Content manages its own scrolling and padding, e.g. a chat with a pinned composer. */
  fill?: boolean;
};

type ModuleDockProps = {
  id: string;
  open: boolean;
  tabs: readonly ModuleDockTab[];
  /** The header tool buttons choose the tab; the dock itself shows no switcher. */
  activeTab: string;
  onClose: () => void;
  /** Focus returns here when the dock closes while focus is inside it. */
  returnFocusRef?: RefObject<HTMLElement | null>;
  /** Content that renders its own header (title + close) instead of the dock's. */
  bare?: { labelledBy: string };
  /** Element to focus when the dock opens; defaults to the active tab or title. */
  initialFocusSelector?: string;
  /**
   * A dock that never closes: the page's own side panel. Names the tab it rests on, which shows no
   * close button and ignores Escape; on the other tabs both call onClose, which goes back to it.
   */
  resident?: string;
  className?: string;
};

/**
 * Auxiliary side dock (AI assistant, recording summary, usage help, …).
 * One dock per module and one tab at a time. It and all its tabs stay mounted while
 * closed or switched away, so drafts and scroll positions survive. Wide screens place it beside the work
 * surface; narrower screens float it over the surface's right edge; phones
 * show it as a full-height sheet. A resident dock is placed by its page instead, inside the work
 * surface, and stays open; its tabs still switch from the header tools.
 */
export function ModuleDock({
  id,
  open,
  tabs,
  activeTab,
  onClose,
  returnFocusRef,
  bare,
  initialFocusSelector,
  resident,
  className
}: ModuleDockProps) {
  const rootRef = useRef<HTMLElement | null>(null);
  const titleId = useId();
  const wasOpen = useRef(open);
  const active = tabs.find((tab) => tab.id === activeTab) ?? tabs[0];
  const atRest = resident !== undefined && active.id === resident;
  const shownTab = useRef(active.id);

  useEffect(() => {
    const root = rootRef.current;
    if (open && !wasOpen.current) {
      const frame = window.requestAnimationFrame(() => {
        const target = (initialFocusSelector && root?.querySelector<HTMLElement>(initialFocusSelector)) ||
          root?.querySelector<HTMLElement>("[data-dock-initial-focus]");
        target?.focus({ preventScroll: true });
      });
      wasOpen.current = true;
      return () => window.cancelAnimationFrame(frame);
    }
    if (!open && wasOpen.current) {
      wasOpen.current = false;
      const focusLeftDock = !document.activeElement || document.activeElement === document.body ||
        Boolean(root?.contains(document.activeElement));
      const target = returnFocusRef?.current;
      if (focusLeftDock && target?.isConnected) target.focus({ preventScroll: true });
    }
  }, [open, initialFocusSelector, returnFocusRef]);

  // A resident dock has no opening to hang focus on, so a tab switch does it. Coming back to the
  // resting tab from inside (close, Escape) returns focus to the tool that left it; any other switch
  // came from a header tool or a page link, so focus follows into the dock.
  useEffect(() => {
    if (resident === undefined || shownTab.current === active.id) return;
    shownTab.current = active.id;
    const root = rootRef.current;
    const focusInDock = !document.activeElement || document.activeElement === document.body ||
      Boolean(root?.contains(document.activeElement));
    const back = returnFocusRef?.current;
    if (active.id === resident && focusInDock && back?.isConnected) {
      back.focus({ preventScroll: true });
      return;
    }
    const frame = window.requestAnimationFrame(() => {
      const body = root?.querySelector<HTMLElement>(`[data-dock-tab="${active.id}"]`);
      const target = (initialFocusSelector && body?.querySelector<HTMLElement>(initialFocusSelector)) ||
        root?.querySelector<HTMLElement>("[data-dock-initial-focus]");
      // Unlike an opening dock, this one may sit below the canvas on narrow screens: let focus scroll it in.
      target?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [active.id, resident, initialFocusSelector, returnFocusRef]);

  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  // Escape closes the dock when focus is inside it, or nowhere in particular (e.g. after an
  // action button inside it disappeared). Focus in other page controls keeps their own Escape.
  useEffect(() => {
    if (!open || atRest) return;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      const active = document.activeElement;
      if (active && active !== document.body && !rootRef.current?.contains(active)) return;
      event.preventDefault();
      closeRef.current();
    }
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [open, atRest]);

  return (
    <aside
      ref={rootRef}
      id={id}
      className={["np-module-dock", bare ? "is-bare" : "", resident !== undefined ? "is-resident" : "", className].filter(Boolean).join(" ")}
      aria-labelledby={bare ? bare.labelledBy : titleId}
      hidden={!open}
    >
      {bare ? null : (
        <header className="np-module-dock__header">
          <h2 id={titleId} tabIndex={-1} data-dock-initial-focus="">
            {active.icon}
            {active.label}
          </h2>
          {atRest ? null : (
            <button type="button" className="np-module-dock__close" aria-label={`关闭${active.label}`} onClick={onClose}>
              <X aria-hidden="true" />
            </button>
          )}
        </header>
      )}
      {/* Every tab stays mounted, so switching to help keeps the assistant's draft and scroll. */}
      {tabs.map((tab) => (
        <div
          key={tab.id}
          className={`np-module-dock__body${tab.fill ? " is-fill" : ""}`}
          data-dock-tab={tab.id}
          role={!bare && tabs.length > 1 ? "region" : undefined}
          aria-label={!bare && tabs.length > 1 ? tab.label : undefined}
          hidden={tab.id !== active.id}
        >
          {tab.content}
        </div>
      ))}
    </aside>
  );
}
