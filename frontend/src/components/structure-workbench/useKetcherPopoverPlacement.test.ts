// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { placeKetcherContextMenus, placeKetcherPopovers } from "./useKetcherPopoverPlacement";

function rect(left: number, top: number, width = 0, height = 0) {
  return () => ({ left, top, x: left, y: top, width, height, right: left + width, bottom: top + height, toJSON: () => ({}) });
}

/** A stage at (300, 100) sized 1000 × 800, holding one Ketcher menu. */
function setup({ origin, left, top, width = 200, height = 130 }: {
  origin: [number, number];
  left: number;
  top: number;
  width?: number;
  height?: number;
}) {
  const host = document.createElement("div");
  host.getBoundingClientRect = rect(300, 100, 1000, 800);
  const root = document.createElement("div");
  root.className = "MuiPopover-root";
  root.getBoundingClientRect = rect(origin[0], origin[1]);
  const paper = document.createElement("div");
  paper.className = "MuiPaper-root";
  paper.style.left = `${left}px`;
  paper.style.top = `${top}px`;
  Object.defineProperty(paper, "offsetWidth", { value: width });
  Object.defineProperty(paper, "offsetHeight", { value: height });
  root.append(paper);
  host.append(root);
  return { host, paper };
}

describe("placeKetcherPopovers", () => {
  it("moves a menu back by its containing block's offset from the viewport", () => {
    const { host, paper } = setup({ origin: [321, 121], left: 700, top: 153 });
    placeKetcherPopovers(host);
    expect(paper.style.translate).toBe("-321px -121px");
  });

  it("leaves a menu alone when its containing block is the viewport and it fits", () => {
    const { host, paper } = setup({ origin: [0, 0], left: 700, top: 153 });
    placeKetcherPopovers(host);
    expect(paper.style.translate).toBe("");
  });

  it("keeps a menu that opens at the stage's right end inside the stage", () => {
    // Right edge would be 1191 + 200 = 1391; the stage allows 1300 − 8 = 1292, so 99px more.
    const { host, paper } = setup({ origin: [321, 121], left: 1191, top: 153 });
    placeKetcherPopovers(host);
    expect(paper.style.translate).toBe("-420px -121px");
  });

  it("keeps a menu that would run past the stage's bottom inside the stage", () => {
    // Bottom would be 820 + 130 = 950; the stage allows 900 − 8 = 892, so 58px up.
    const { host, paper } = setup({ origin: [0, 0], left: 700, top: 820 });
    placeKetcherPopovers(host);
    expect(paper.style.translate).toBe("0px -58px");
  });
});

/** The same stage at (300, 100) sized 1000 × 800, holding Ketcher's right-click menu. */
function setupContextMenu({ origin, left, top, width = 200, height = 200, submenu }: {
  origin: [number, number];
  left: number;
  top: number;
  width?: number;
  height?: number;
  submenu?: { item: [number, number, number, number]; width: number; height: number };
}) {
  const host = document.createElement("div");
  host.getBoundingClientRect = rect(300, 100, 1000, 800);
  const menu = document.createElement("div");
  menu.className = "contexify";
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
  // A fixed box sits at its containing block's origin plus left/top, plus any translate.
  menu.getBoundingClientRect = () => {
    const [tx = "0", ty = "0"] = menu.style.translate.split(" ");
    return rect(origin[0] + left + (parseFloat(tx) || 0), origin[1] + top + (parseFloat(ty) || 0), width, height)();
  };
  Object.defineProperty(menu, "offsetWidth", { value: width });
  Object.defineProperty(menu, "offsetHeight", { value: height });
  let sub: HTMLElement | null = null;
  if (submenu) {
    const item = document.createElement("div");
    item.className = "contexify_item";
    item.getBoundingClientRect = rect(...submenu.item);
    sub = document.createElement("div");
    sub.className = "contexify contexify_submenu";
    Object.defineProperty(sub, "offsetWidth", { value: submenu.width });
    Object.defineProperty(sub, "offsetHeight", { value: submenu.height });
    item.append(sub);
    menu.append(item);
  }
  host.append(menu);
  return { host, menu, sub };
}

describe("placeKetcherContextMenus", () => {
  it("opens the menu at the pointer when its containing block is offset", () => {
    // Ketcher wrote back a box already offset by (321, 121): the menu sits at (1100, 668).
    const { host, menu } = setupContextMenu({ origin: [321, 121], left: 779, top: 547 });
    placeKetcherContextMenus(host, { x: 497, y: 427 });
    expect(menu.style.translate).toBe("-603px -241px");
  });

  it("opens to the pointer's left and above it near the stage's far corner", () => {
    // From (1250, 850) a 200 × 200 menu would end at (1450, 1050), past (1292, 892).
    const { host, menu } = setupContextMenu({ origin: [0, 0], left: 1250, top: 850 });
    placeKetcherContextMenus(host, { x: 1250, y: 850 });
    expect(menu.style.translate).toBe("-200px -200px");
  });

  it("does nothing until a pointer is known", () => {
    const { host, menu } = setupContextMenu({ origin: [321, 121], left: 779, top: 547 });
    placeKetcherContextMenus(host, null);
    expect(menu.style.translate).toBe("");
  });

  it("opens a submenu leftward and upward when the stage has no room right or below", () => {
    const { host, sub } = setupContextMenu({
      origin: [0, 0], left: 1000, top: 600,
      submenu: { item: [1000, 800, 200, 30], width: 200, height: 300 }
    });
    placeKetcherContextMenus(host, { x: 1000, y: 600 });
    expect(sub!.style.left).toBe("auto");
    expect(sub!.style.right).toBe("100%");
    // Up to the item's bottom: 830 − 300 = 530, i.e. 270px above the item's top.
    expect(sub!.style.top).toBe("-270px");
  });

  it("pins a submenu taller than the room either way to the stage's bottom", () => {
    const { host, sub } = setupContextMenu({
      origin: [0, 0], left: 400, top: 300,
      submenu: { item: [400, 400, 200, 30], width: 200, height: 700 }
    });
    placeKetcherContextMenus(host, { x: 400, y: 300 });
    expect(sub!.style.left).toBe("100%");
    // Neither 400 + 700 ≤ 892 nor 430 − 700 ≥ 108: as low as fits, 892 − 700 = 192.
    expect(sub!.style.top).toBe("-208px");
  });
});
