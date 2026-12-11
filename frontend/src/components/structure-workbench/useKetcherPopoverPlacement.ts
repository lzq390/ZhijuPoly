import { useEffect, type RefObject } from "react";

const EDGE = 8;

function isPopoverRoot(node: Node): node is HTMLElement {
  return node instanceof HTMLElement && node.classList.contains("MuiPopover-root");
}

function isContextMenu(node: Node): node is HTMLElement {
  return node instanceof HTMLElement && node.classList.contains("contexify") && !node.classList.contains("contexify_submenu");
}

function translateOf(element: HTMLElement): [number, number] {
  const [x = "0", y = "0"] = element.style.translate.split(/\s+/);
  return [Number.parseFloat(x) || 0, Number.parseFloat(y) || 0];
}

/** Start at `point`, or end there when starting there would cross `max`; then keep within [min, max]. */
function fitAt(point: number, size: number, min: number, max: number) {
  const start = point + size > max ? point - size : point;
  return Math.max(min, Math.min(start, max - size));
}

export type Point = { x: number; y: number };

/** The editor's visible box: the stage, or Ketcher's root while that is in fullscreen. */
function frameOf(host: HTMLElement) {
  const full = document.fullscreenElement;
  return (full && host.contains(full) ? full : host).getBoundingClientRect();
}

/**
 * Puts each Ketcher menu under `host` where MUI meant it to be (viewport coordinates), then keeps
 * it inside the host, whose overflow would otherwise clip it and make the clipped part unclickable.
 */
export function placeKetcherPopovers(host: HTMLElement) {
  const bounds = frameOf(host);
  for (const root of host.querySelectorAll<HTMLElement>(".MuiPopover-root")) {
    const paper = root.querySelector<HTMLElement>(".MuiPaper-root");
    if (!paper) continue;
    // The root is fixed with inset 0, so its box starts at the origin of its containing block.
    const origin = root.getBoundingClientRect();
    let dx = -origin.left;
    let dy = -origin.top;
    // MUI writes the intended viewport position as top/left; sizes ignore its scale animation.
    const left = Number.parseFloat(paper.style.left);
    const top = Number.parseFloat(paper.style.top);
    if (Number.isFinite(left)) {
      const overRight = left + paper.offsetWidth - (bounds.right - EDGE);
      if (overRight > 0) dx -= Math.min(overRight, Math.max(0, left - (bounds.left + EDGE)));
    }
    if (Number.isFinite(top)) {
      const overBottom = top + paper.offsetHeight - (bounds.bottom - EDGE);
      if (overBottom > 0) dy -= Math.min(overBottom, Math.max(0, top - (bounds.top + EDGE)));
    }
    paper.style.translate = dx || dy ? `${Math.round(dx)}px ${Math.round(dy)}px` : "";
  }
}

/**
 * Ketcher's right-click menu (react-contexify) is fixed and placed in viewport coordinates, then
 * Ketcher re-reads its box and writes that back as left/top. Inside the workbench the box is
 * already offset by the fixed containing block (see below), so the menu lands that offset away
 * from the pointer, twice over, and is often clipped by the stage. This opens it at the pointer
 * (`pointer`, viewport coordinates) instead, flipped to the pointer's other side where it would
 * cross the stage's edge, and opens each submenu on the side and at the end that fit the stage.
 */
export function placeKetcherContextMenus(host: HTMLElement, pointer: Point | null) {
  if (!pointer) return;
  const bounds = frameOf(host);
  const [minX, maxX, minY, maxY] = [bounds.left + EDGE, bounds.right - EDGE, bounds.top + EDGE, bounds.bottom - EDGE];
  for (const menu of host.querySelectorAll<HTMLElement>(".contexify:not(.contexify_submenu)")) {
    const left = Number.parseFloat(menu.style.left);
    const top = Number.parseFloat(menu.style.top);
    if (!Number.isFinite(left) || !Number.isFinite(top)) continue;
    const box = menu.getBoundingClientRect();
    const [tx, ty] = translateOf(menu);
    // Where left/top alone put the menu, without the translate this function adds.
    const atX = box.left - tx;
    const atY = box.top - ty;
    const dx = fitAt(pointer.x, menu.offsetWidth, minX, maxX) - atX;
    const dy = fitAt(pointer.y, menu.offsetHeight, minY, maxY) - atY;
    const next = dx || dy ? `${Math.round(dx)}px ${Math.round(dy)}px` : "";
    if (menu.style.translate !== next) menu.style.translate = next;
    // Submenus hang off their item; parents come first in document order, so each item is
    // measured after its own menu has moved.
    for (const submenu of menu.querySelectorAll<HTMLElement>(".contexify_submenu")) {
      const item = submenu.parentElement;
      if (!item) continue;
      const anchor = item.getBoundingClientRect();
      const width = submenu.offsetWidth;
      const height = submenu.offsetHeight;
      // To the item's right unless only the left side has room for it.
      const toLeft = anchor.right + width > maxX && anchor.left - width >= minX;
      // Down from the item, else up to its bottom, else as low as the stage allows.
      const fromTop = anchor.top + height <= maxY ? anchor.top
        : anchor.bottom - height >= minY ? anchor.bottom - height
          : Math.max(minY, maxY - height);
      Object.assign(submenu.style, {
        left: toLeft ? "auto" : "100%",
        right: toLeft ? "100%" : "auto",
        top: `${Math.round(fromTop - anchor.top)}px`,
        bottom: "auto"
      });
    }
  }
}

/**
 * Ketcher places its own menus (zoom and others) with viewport coordinates but renders them inside
 * its root. In the workbench, the 2D/3D flip layers (transform) and container queries make an
 * ancestor the containing block for fixed elements, so those menus land offset by that ancestor's
 * position: off the trigger, clipped by the canvas stage, or off screen. This puts them back under
 * their triggers and inside the stage. The separate `translate` property leaves MUI's own
 * transform animation untouched.
 */
export function useKetcherPopoverPlacement(hostRef: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const frames: number[] = [];
    let timer = 0;
    let pointer: Point | null = null;
    const place = () => {
      placeKetcherPopovers(host);
      placeKetcherContextMenus(host, pointer);
    };
    // The right-click menu opens at the pointer; remember where that was.
    const onContextMenu = (event: MouseEvent) => {
      pointer = { x: event.clientX, y: event.clientY };
    };
    // Ketcher rewrites the menu's left/top a tick after it appears; follow those writes.
    const menuStyle = new MutationObserver(place);
    // MUI may write the position a frame after insertion, so check again then and after its
    // entering transition.
    const placeSoon = () => {
      place();
      frames.push(window.requestAnimationFrame(() => {
        place();
        frames.push(window.requestAnimationFrame(place));
      }));
      window.clearTimeout(timer);
      timer = window.setTimeout(place, 320);
    };
    // Only react when a popover is inserted; drawing on the canvas also adds nodes all the time.
    const observer = new MutationObserver((records) => {
      const added = records.flatMap((record) => [...record.addedNodes]);
      const menus = added.flatMap((node) => node instanceof HTMLElement
        ? [node, ...node.querySelectorAll<HTMLElement>(".contexify")].filter(isContextMenu)
        : []);
      menus.forEach((menu) => menuStyle.observe(menu, { attributes: true, attributeFilter: ["style"] }));
      if (menus.length || added.some(isPopoverRoot)) placeSoon();
    });
    observer.observe(host, { childList: true, subtree: true });
    host.addEventListener("contextmenu", onContextMenu, true);
    window.addEventListener("resize", place);
    return () => {
      observer.disconnect();
      menuStyle.disconnect();
      host.removeEventListener("contextmenu", onContextMenu, true);
      window.removeEventListener("resize", place);
      frames.forEach((frame) => window.cancelAnimationFrame(frame));
      window.clearTimeout(timer);
    };
  }, [hostRef]);
}
