import { StructureWorkspace } from "../structure/workspace";
// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { REVERSE_DESIGN_DEMO_SMILES } from "../constants/reverseDesignDefaults";
import type { StructureWorkspaceContext } from "../types";
import {
  StructureWorkbenchPage,
  type StructureWorkbenchHandle
} from "./StructureWorkbenchPage";

vi.mock("@structure-editor-engine", () => import("../test/structureEditorEngineMock"));

const mocks = vi.hoisted(() => ({
  canvasState: { isFlipped: false },
  streamWorkbench: vi.fn(),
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
  predictMonomerPrecursors: vi.fn()
}));

vi.mock("../services/assistantStream", () => ({ streamAssistantRequest: mocks.streamWorkbench }));
vi.mock("../services/workbenchAssistant", async importOriginal => ({
  ...await importOriginal<typeof import("../services/workbenchAssistant")>(),
  getWorkbenchAssistantStatus: async () => ({ enabled: true, configured: true })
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
  predictMonomerPrecursors: mocks.predictMonomerPrecursors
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

describe("StructureWorkbenchPage", () => {
  it("使用独立工作台结构，并保留完整工具行为", async () => {
    const view = renderPage();

    expect(view.container.querySelector(".np-structure-workbench")).toBeTruthy();
    expect(view.container.querySelector(".tg-reverse-page")).toBeNull();
    expect(screen.getByRole("heading", { name: "结构工作台" })).toBeTruthy();
    expect(screen.queryByTestId("structure-preview-3d")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "加载示例" }));
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith(REVERSE_DESIGN_DEMO_SMILES));

    expect(document.querySelector("[data-structure-editor]")).not.toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "3D构象" }));
    await waitFor(() => expect(mocks.toggle3D).toHaveBeenCalledOnce());
    expect(screen.getByTestId("structure-preview-3d").textContent).toBe("*CC*");
    expect(view.container.querySelector(".np-sw-editor")?.classList.contains("is-flipped")).toBe(true);
    expect(screen.getByRole("button", { name: "2D画布" }).getAttribute("aria-pressed")).toBe("true");
    expect(view.container.querySelector(".np-sw-editor__layer--2d")?.hasAttribute("inert")).toBe(true);
    expect(view.container.querySelector(".np-sw-editor__layer--3d")?.hasAttribute("inert")).toBe(false);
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

  it("默认页面不再展示原版没有的说明和状态组件", () => {
    renderPage();

    expect(screen.queryByText("统一管理结构输入、二维编辑、三维预览与下游科研任务")).toBeNull();
    expect(screen.queryByLabelText("工作台状态")).toBeNull();
    expect(screen.queryByText("文本优先模式")).toBeNull();
    expect(screen.getByRole("button", { name: "清空画布" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "生成SMILES" }).classList.contains("is-primary")).toBe(true);
  });

  it("外部功能保持同步，反推快捷入口交给应用导航守卫同步", async () => {
    const onOpenModule = vi.fn();
    renderPage(makeStructure(), onOpenModule);

    fireEvent.click(screen.getByRole("button", { name: "功能参数" }));
    fireEvent.click(screen.getByRole("button", { name: "打开数据库查询" }));
    await waitFor(() => expect(onOpenModule).toHaveBeenCalledWith("databaseQuery"));
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "功能参数" }));
    fireEvent.click(screen.getByRole("button", { name: "打开单体逆合成反推" }));
    expect(screen.queryByLabelText("目标单体 SMILES")).toBeNull();
    expect(onOpenModule).toHaveBeenLastCalledWith("monomerRetrosynthesis");
    expect(onOpenModule).toHaveBeenCalledTimes(2);
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);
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
    fireEvent.click(screen.getByRole("button", { name: "功能参数" }));
    fireEvent.click(screen.getByRole("button", { name: label }));

    await waitFor(() => expect(onOpenModule).toHaveBeenCalledWith(moduleId));
    expect(onOpenModule).toHaveBeenCalledTimes(1);
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledTimes(1);
  });

  it("结构助手发送纯文本建议且不触发科研任务", async () => {
    mocks.streamWorkbench.mockImplementation(async (_route, _payload, emit) => {
      emit({ event: "done", data: { message: "星号表示连接点。" } });
    });
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
    const question = "结构 SMILES 里的星号通常怎样表示连接点？";
    fireEvent.click(screen.getByRole("button", { name: question }));
    expect((screen.getByLabelText("发送给结构 AI 助手的消息") as HTMLTextAreaElement).value).toBe(question);
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
    await screen.findByText("星号表示连接点。");
    expect(mocks.streamWorkbench.mock.calls[0][0]).toBe("workbench");
    expect(mocks.streamWorkbench.mock.calls[0][1]).not.toHaveProperty("page_context");
    expect(mocks.predictMonomerPrecursors).not.toHaveBeenCalled();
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

  it("Escape 关闭浮层并恢复触发按钮焦点", async () => {
    renderPage();
    const trigger = screen.getByRole("button", { name: "功能参数" });
    fireEvent.click(trigger);
    expect(screen.getByRole("dialog", { name: "选择功能" })).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(screen.queryByRole("dialog", { name: "选择功能" })).toBeNull();
  });
});
