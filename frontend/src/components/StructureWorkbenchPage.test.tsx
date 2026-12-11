import { StructureWorkspace } from "../structure/workspace";
// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StructureWorkspaceContext } from "../types";
import {
  StructureWorkbenchPage,
  type StructureWorkbenchHandle
} from "./StructureWorkbenchPage";

vi.mock("@structure-editor-engine", () => import("../test/structureEditorEngineMock"));

const mocks = vi.hoisted(() => ({
  canvasState: { isFlipped: false },
  loadStructure: vi.fn(),
  clearCanvas: vi.fn(),
  importImageFile: vi.fn(),
  syncSmilesFromCanvas: vi.fn(),
  toggle3D: vi.fn(),
  copySmiles: vi.fn(),
  updateSmilesDraft: vi.fn(),
  flushSmilesDraft: vi.fn(),
  cancelSmilesDraftSync: vi.fn(),
  adoptCanvasSmiles: vi.fn(),
  handleEditorLoad: vi.fn(),
  setFeedback: vi.fn(),
  predictMonomerPrecursors: vi.fn(),
  fetchStructureDescriptors: vi.fn()
}));

vi.mock("../hooks/useTgStructureCanvas", () => ({
  useTgStructureCanvas: ({ structure }: { structure: { smiles: string } }) => ({
    fileInputRef: { current: null },
    handleEditorLoad: mocks.handleEditorLoad,
    isEditorReady: true,
    isFlipped: mocks.canvasState.isFlipped,
    isFlipping: false,
    isImportingImage: false,
    isLoadingStructure: false,
    isClearing: false,
    isSyncing: false,
    isBusy: false,
    feedback: null,
    setFeedback: mocks.setFeedback,
    copyState: "idle",
    smilesDraft: structure.smiles,
    smilesDraftState: "synced",
    smilesDraftError: null,
    updateSmilesDraft: mocks.updateSmilesDraft,
    flushSmilesDraft: mocks.flushSmilesDraft,
    cancelSmilesDraftSync: mocks.cancelSmilesDraftSync,
    adoptCanvasSmiles: mocks.adoptCanvasSmiles,
    loadStructure: mocks.loadStructure,
    clearCanvas: mocks.clearCanvas,
    importImageFile: mocks.importImageFile,
    syncSmilesFromCanvas: mocks.syncSmilesFromCanvas,
    syncBeforeLeave: async () => {
      await mocks.syncSmilesFromCanvas({ preserveExisting: true, quiet: true });
      return { status: "saved" as const };
    },
    toggle3D: mocks.toggle3D,
    copySmiles: mocks.copySmiles
  })
}));

vi.mock("../services/api", () => ({
  ApiRequestError: class ApiRequestError extends Error {},
  predictMonomerPrecursors: mocks.predictMonomerPrecursors,
  fetchStructureDescriptors: mocks.fetchStructureDescriptors
}));

vi.mock("./StructurePreview3D", () => ({
  StructurePreview3D: ({ smiles }: { smiles: string }) => (
    <div data-testid="structure-preview-3d">{smiles}</div>
  )
}));

let mobileMatches = false;

function installMatchMedia() {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    value: vi.fn().mockImplementation(() => ({
      matches: mobileMatches,
      media: "(max-width: 767px)",
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn()
    }))
  });
}

function makeStructure(smiles = "*CC*"): StructureWorkspaceContext {
  return {
    smiles,
    setSmiles: vi.fn(),
    workspace: new StructureWorkspace(smiles),
    getCurrentSmiles: vi.fn().mockResolvedValue(smiles)
  };
}

function renderPage(structure = makeStructure(), onOpenModule = vi.fn()) {
  return {
    structure,
    onOpenModule,
    ...render(<StructureWorkbenchPage structure={structure} onOpenModule={onOpenModule} />)
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.canvasState.isFlipped = false;
  mobileMatches = false;
  installMatchMedia();
  mocks.loadStructure.mockResolvedValue(true);
  mocks.clearCanvas.mockResolvedValue(true);
  mocks.importImageFile.mockResolvedValue(true);
  mocks.syncSmilesFromCanvas.mockResolvedValue("*CC*");
  mocks.toggle3D.mockImplementation(async () => {
    mocks.canvasState.isFlipped = true;
    return true;
  });
  mocks.flushSmilesDraft.mockResolvedValue(true);
  mocks.cancelSmilesDraftSync.mockResolvedValue(undefined);
});

afterEach(() => cleanup());

// The side panel rests on AI 助手; 选择功能 opens from the header tool (a second press would close it).
function openModules() {
  const open = screen.queryByRole("region", { name: "选择功能" });
  if (open) return open;
  fireEvent.click(screen.getByRole("button", { name: "选择功能" }));
  return screen.getByRole("region", { name: "选择功能" });
}

describe("StructureWorkbenchPage", () => {
  it("使用精密白页面与共享画板，示例菜单经由画板载入，2D / 3D 分段切换", async () => {
    const view = renderPage();

    const root = view.container.querySelector(".np-structure-workbench");
    expect(root?.classList.contains("np-precision")).toBe(true);
    // Reaction and annotation tools stay: only the single-unit pages hide them.
    expect(root?.classList.contains("np-precision--single-unit")).toBe(false);
    expect(view.container.querySelector(".tg-reverse-page")).toBeNull();
    expect(screen.getByRole("heading", { name: "结构工作台" })).toBeTruthy();
    expect(screen.queryByTestId("structure-preview-3d")).toBeNull();
    expect(document.querySelector("[data-structure-editor]")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "加载示例" }));
    const menu = screen.getByRole("menu", { name: "示例结构" });
    fireEvent.click(within(menu).getByRole("menuitem", { name: /PMMA/ }));
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith("*CC(*)(C)C(=O)OC"));
    expect(screen.queryByRole("menu", { name: "示例结构" })).toBeNull();

    const switcher = screen.getByRole("group", { name: "画板视图" });
    expect(within(switcher).getByRole("button", { name: "2D画布" }).getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(within(switcher).getByRole("button", { name: "3D构象" }));
    await waitFor(() => expect(mocks.toggle3D).toHaveBeenCalledOnce());
    expect(screen.getByTestId("structure-preview-3d").textContent).toBe("*CC*");
    expect(view.container.querySelector(".np-sw-editor")?.classList.contains("is-flipped")).toBe(true);
    expect(view.container.querySelector(".np-sw-editor__layer--2d")?.hasAttribute("inert")).toBe(true);
    expect(view.container.querySelector(".np-sw-editor__layer--3d")?.hasAttribute("inert")).toBe(false);
  });

  it("空画板显示示例卡片，有结构时不显示", async () => {
    const view = renderPage(makeStructure(""));
    const examples = screen.getByRole("list", { name: "示例结构" });
    fireEvent.click(within(examples).getByRole("button", { name: /PS/ }));
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith("*CC(*)c1ccccc1"));
    view.unmount();

    renderPage(makeStructure("*CC*"));
    expect(screen.queryByRole("list", { name: "示例结构" })).toBeNull();
  });

  it("允许编辑 SMILES，并触发自动同步队列与复制行为", () => {
    renderPage();
    const input = screen.getByLabelText("SMILES 输入，自动同步到画板") as HTMLTextAreaElement;

    expect(input.readOnly).toBe(false);
    expect(input.value).toBe("*CC*");
    fireEvent.change(input, { target: { value: "*CO*" } });
    expect(mocks.updateSmilesDraft).toHaveBeenCalledWith("*CO*");
    fireEvent.click(screen.getByRole("button", { name: "复制当前 SMILES 输入" }));
    expect(mocks.copySmiles).toHaveBeenCalledWith("*CC*");
    expect(screen.queryByRole("button", { name: "应用结构" })).toBeNull();
  });

  it("共享结构变化直接反映到可编辑 SMILES 输入框", () => {
    const structure = makeStructure("CC");
    const view = render(<StructureWorkbenchPage structure={structure} onOpenModule={vi.fn()} />);
    expect((screen.getByLabelText("SMILES 输入，自动同步到画板") as HTMLTextAreaElement).value).toBe("CC");

    view.rerender(
      <StructureWorkbenchPage structure={{ ...structure, smiles: "NN" }} onOpenModule={vi.fn()} />
    );
    expect((screen.getByLabelText("SMILES 输入，自动同步到画板") as HTMLTextAreaElement).value).toBe("NN");
  });

  it("工具条把清空画布放在最后，键盘可跳过画板工具", () => {
    renderPage();
    const toolbar = screen.getByRole("banner", { name: "结构工作台工具栏" });
    expect(within(toolbar).getAllByRole("button").at(-1)?.textContent).toContain("清空画布");
    expect(screen.queryByLabelText("工作台状态")).toBeNull();

    const skip = screen.getByRole("navigation", { name: "跳过画板工具" });
    fireEvent.click(within(skip).getByRole("link", { name: "跳到 SMILES 输入" }));
    expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "SMILES 输入，自动同步到画板" }));
  });

  it("选择功能在右栏按用法分组，打开前先同步画板；反推交给应用导航守卫同步", async () => {
    const onOpenModule = vi.fn();
    renderPage(makeStructure(), onOpenModule);

    const panel = openModules();
    expect(within(panel).getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent)).toEqual([
      "直接使用画板4",
      "以当前结构为输入4",
      "结构输入可选1"
    ]);
    fireEvent.click(within(panel).getByRole("button", { name: "打开数据库查询" }));
    await waitFor(() => expect(onOpenModule).toHaveBeenCalledWith("databaseQuery"));
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);

    fireEvent.click(within(openModules()).getByRole("button", { name: "打开单体逆合成反推" }));
    expect(screen.queryByLabelText("目标单体 SMILES")).toBeNull();
    expect(onOpenModule).toHaveBeenLastCalledWith("monomerRetrosynthesis");
    expect(onOpenModule).toHaveBeenCalledTimes(2);
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);
  });

  it("SMILES 无法解析时不离开页面", async () => {
    const onOpenModule = vi.fn();
    mocks.flushSmilesDraft.mockResolvedValue(false);
    renderPage(makeStructure(), onOpenModule);
    fireEvent.click(within(openModules()).getByRole("button", { name: "打开均聚物性质预测" }));
    await waitFor(() => expect(mocks.flushSmilesDraft).toHaveBeenCalledOnce());
    expect(onOpenModule).not.toHaveBeenCalled();
    expect(mocks.syncSmilesFromCanvas).not.toHaveBeenCalled();
    expect(screen.getByRole("region", { name: "选择功能" })).toBeTruthy();
  });

  it.each([
    ["databaseQuery", "打开数据库查询"],
    ["homopolymerPrediction", "打开均聚物性质预测"],
    ["explorer", "打开聚合物相似性探索"],
    ["monomerDft", "打开单体 DFT"],
    ["monomerPolymerization", "打开单体正向聚合"],
    ["reverseDesign", "打开Tg 逆向设计"],
    ["conditionalGeneration", "打开条件聚合物生成"],
    ["polytaoGeneration", "打开聚合物生成"]
  ] as const)("模块 %s 保持同步一次、导航一次", async (moduleId, label) => {
    const onOpenModule = vi.fn();
    renderPage(makeStructure(), onOpenModule);
    fireEvent.click(within(openModules()).getByRole("button", { name: label }));

    await waitFor(() => expect(onOpenModule).toHaveBeenCalledWith(moduleId));
    expect(onOpenModule).toHaveBeenCalledTimes(1);
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);
  });

  it("AI 助手是常驻右栏：默认显示、占满整栏，没有关闭按钮，Escape 不离开它", () => {
    renderPage();
    const assistant = screen.getByRole("button", { name: "AI 助手" });
    expect(assistant.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("button", { name: "选择功能" }).getAttribute("aria-pressed")).toBe("false");
    const panel = screen.getByRole("region", { name: "AI 助手" });
    expect(panel.closest(".np-hp-workbench")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "选择功能" })).toBeNull();
    expect(screen.queryByRole("button", { name: "关闭AI 助手" })).toBeNull();
    // 结构信息 stays in the row under the canvas, not in the side column.
    expect(document.querySelector(".np-sw-workspace .np-hp-facts")).toBeTruthy();
    expect(document.querySelector(".np-sw-side .np-hp-facts")).toBeNull();

    fireEvent.click(assistant);
    expect(screen.getByRole("region", { name: "AI 助手" })).toBe(panel);
    fireEvent.keyDown(within(panel).getByRole("textbox", { name: "发送给 AI 助手的消息" }), { key: "Escape" });
    expect(screen.getByRole("region", { name: "AI 助手" })).toBe(panel);
  });

  it("选择功能在同一栏打开，结构信息留在画板下方；关闭或再按一次入口回到 AI 助手", async () => {
    renderPage();
    const trigger = screen.getByRole("button", { name: "选择功能" });
    fireEvent.click(trigger);
    expect(trigger.getAttribute("aria-pressed")).toBe("true");
    expect(screen.queryByRole("region", { name: "AI 助手" })).toBeNull();
    const panel = screen.getByRole("region", { name: "选择功能" });
    await waitFor(() => expect(document.activeElement).toBe(within(panel).getByRole("button", { name: "打开数据库查询" })));
    // The list closes with what opening does, as 使用说明 says.
    expect(within(panel).getByText("打开前先同步画板，功能里用的就是这个结构。")).toBeTruthy();
    // The facts do not move into the side column, so the canvas keeps its height.
    expect(document.querySelector(".np-sw-workspace .np-hp-facts")).toBeTruthy();
    expect(document.querySelector(".np-sw-side .np-hp-facts")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "关闭选择功能" }));
    expect(screen.getByRole("region", { name: "AI 助手" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "选择功能" })).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(screen.getByRole("button", { name: "AI 助手" }).getAttribute("aria-pressed")).toBe("true");

    fireEvent.click(trigger);
    fireEvent.click(trigger);
    expect(screen.getByRole("region", { name: "AI 助手" })).toBeTruthy();
    expect(trigger.getAttribute("aria-pressed")).toBe("false");
  });

  it("AI 助手与选择功能、使用说明共用一个右栏，问题只留在本页", () => {
    renderPage();
    const panel = screen.getByRole("region", { name: "AI 助手" });
    expect(within(panel).getByLabelText("AI 可读取的页面内容").textContent).toContain("*CC*");
    expect(within(panel).getByText("AI 助手暂未开放，问题只留在本页")).toBeTruthy();
    expect(within(panel).getByText("这个结构，想先看哪一点？")).toBeTruthy();

    expect(within(within(panel).getByRole("list", { name: "可以这样问" })).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "解释当前结构中的主要官能团",
      "这个结构的 SMILES 写法有没有问题？",
      "推荐适合当前结构的下一步功能"
    ]);
    fireEvent.click(within(panel).getByRole("button", { name: "解释当前结构中的主要官能团" }));
    const log = within(panel).getByRole("log", { name: "对话" });
    expect(within(within(panel).getByRole("list", { name: "接着问" })).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "这个结构的 SMILES 写法有没有问题？",
      "推荐适合当前结构的下一步功能",
      "这个重复单元属于哪一类聚合物？"
    ]);
    expect(within(log).getByText("解释当前结构中的主要官能团")).toBeTruthy();
    expect(within(log).getByText("AI 助手暂未开放，还不能回答问题。")).toBeTruthy();
    expect(mocks.predictMonomerPrecursors).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "使用说明" }));
    expect(screen.queryByRole("region", { name: "AI 助手" })).toBeNull();
    expect(screen.getByRole("region", { name: "使用说明" })).toBeTruthy();
    // Panels stay mounted: the conversation survives a switch.
    fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
    expect(within(screen.getByRole("region", { name: "AI 助手" })).getByText("解释当前结构中的主要官能团")).toBeTruthy();
  });

  it("空画板时 AI 助手给出画结构相关的问题", () => {
    renderPage(makeStructure(""));
    const panel = screen.getByRole("region", { name: "AI 助手" });
    expect(within(panel).getByLabelText("AI 可读取的页面内容").textContent).toContain("尚未添加结构");
    expect(within(panel).getByText("想从哪个结构开始？")).toBeTruthy();
    expect(within(within(panel).getByRole("list", { name: "可以这样问" })).getAllByRole("button").map((button) => button.textContent)).toEqual([
      "怎样在画板上标出重复单元的连接点？",
      "怎样从文献图片里识别结构？",
      "结构工作台能把结构送到哪些功能？"
    ]);
  });

  it("手机与桌面一样直接挂载原版 Ketcher 工作区", () => {
    mobileMatches = true;
    installMatchMedia();
    renderPage();

    expect(screen.getByTitle("结构工作台结构编辑器")).toBeTruthy();
    expect(screen.queryByText("文本优先模式")).toBeNull();
  });

  it("暴露导航前静默同步接口", async () => {
    const ref = createRef<StructureWorkbenchHandle>();
    render(<StructureWorkbenchPage ref={ref} structure={makeStructure()} onOpenModule={vi.fn()} />);
    await ref.current?.syncBeforeLeave();
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledWith({ preserveExisting: true, quiet: true });
  });

  it("结构信息留在画板下方，说明按钮在右栏打开使用说明的对应小节", () => {
    renderPage();
    openModules();
    const facts = screen.getByRole("region", { name: "结构信息" });
    expect(facts.closest(".np-sw-workspace")).toBeTruthy();
    fireEvent.click(within(facts).getByRole("button", { name: "结构信息说明" }));
    const help = screen.getByRole("region", { name: "使用说明" });
    expect(help.closest(".np-sw-side")).toBeTruthy();
    expect(within(help).getByRole("heading", { name: "结构信息" })).toBeTruthy();
    // The row stays where it was, so the canvas keeps its height while the side column switches.
    expect(facts.isConnected && facts.closest(".np-sw-workspace")).toBeTruthy();
  });

  it("使用说明在右栏打开，Escape 回到 AI 助手并把焦点还给入口", async () => {
    renderPage();
    const trigger = screen.getByRole("button", { name: "使用说明" });
    fireEvent.click(trigger);
    expect(trigger.getAttribute("aria-pressed")).toBe("true");
    const panel = screen.getByRole("region", { name: "使用说明" });
    expect(within(panel).getByRole("heading", { name: "选择功能" })).toBeTruthy();
    fireEvent.keyDown(screen.getByRole("button", { name: "关闭使用说明" }), { key: "Escape" });
    expect(screen.queryByRole("region", { name: "使用说明" })).toBeNull();
    expect(screen.getByRole("region", { name: "AI 助手" })).toBeTruthy();
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  });
});
