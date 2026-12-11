import { StructureWorkspace } from "../structure/workspace";
// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { StructureWorkspaceContext } from "../types";
import type { TgAssistantSession } from "../hooks/useTgAssistant";
import { REVERSE_DESIGN_DEMO_SMILES } from "../constants/reverseDesignDefaults";
import { getTgAssistantSuggestions, ReverseDesignPage } from "./ReverseDesignPage";

describe("Tg assistant contextual recommendations", () => {
  const base = {
    isLoading: false,
    searchFailed: false,
    hasResultData: false,
    resultCount: 0,
    parametersDirty: false,
    editorReady: true,
    smilesState: "synced" as const,
    hasSmiles: true,
    validationMessage: null,
    targetTg: 450
  };

  it("recommends concrete design starting points for an empty canvas", () => {
    expect(getTgAssistantSuggestions({ ...base, hasSmiles: false })).toEqual([
      "为 450 °C 推荐一个可编辑的起始 SMILES",
      "哪些结构特征最可能帮助接近 450 °C？",
      "为首轮搜索建议相似度阈值和候选数量"
    ]);
  });

  it.each([
    [{ isLoading: true }, "根据当前扫描进度判断搜索是否正常"],
    [{ searchFailed: true }, "根据当前错误定位搜索失败原因"],
    [{ smilesState: "error" as const }, "检查当前 SMILES 为什么无效"],
    [{ validationMessage: "相似度阈值必须在 0–1 之间。" }, "解释并修正当前参数错误：相似度阈值必须在 0–1 之间。"],
    [{ hasResultData: true, parametersDirty: true }, "比较当前参数与上次搜索参数的差异"],
    [{ hasResultData: true, resultCount: 5 }, "比较当前页候选并给出优先验证顺序"],
    [{ hasResultData: true }, "分析本次没有候选的最可能原因"]
  ])("selects the recommendation set for page state %o", (overrides, firstSuggestion) => {
    expect(getTgAssistantSuggestions({ ...base, ...overrides })[0]).toBe(firstSuggestion);
  });
});

vi.mock("@structure-editor-engine", () => import("../test/structureEditorEngineMock"));

const mocks = vi.hoisted(() => ({
  submit: vi.fn(),
  reset: vi.fn(),
  setRequest: vi.fn(),
  resolveSmilesForSearch: vi.fn(),
  clearCanvas: vi.fn(),
  loadStructure: vi.fn(),
  importImageFile: vi.fn(),
  syncSmilesFromCanvas: vi.fn(),
  toggle3D: vi.fn(),
  copySmiles: vi.fn(),
  updateSmilesDraft: vi.fn(),
  flushSmilesDraft: vi.fn(),
  cancelSmilesDraftSync: vi.fn(),
  adoptCanvasSmiles: vi.fn(),
  handleEditorLoad: vi.fn(),
  peekCanvasState: vi.fn(),
  captureCanvasImage: vi.fn(),
  setFeedback: vi.fn(),
  reverseOverrides: {} as Record<string, unknown>,
  canvasOverrides: {} as Record<string, unknown>
}));

vi.mock("../hooks/useReverseDesign", () => ({
  useReverseDesign: () => ({
    request: {
      target_tg: 450,
      smiles: "",
      similarity_threshold: 0.7,
      candidate_size: 200
    },
    setRequest: mocks.setRequest,
    submittedRequest: null,
    isLoading: false,
    error: null,
    data: null,
    job: null,
    submit: mocks.submit,
    reportError: vi.fn(),
    reset: mocks.reset,
    ...mocks.reverseOverrides
  })
}));

vi.mock("../hooks/useTgStructureCanvas", () => ({
  useTgStructureCanvas: () => ({
    fileInputRef: { current: null },
    handleEditorLoad: mocks.handleEditorLoad,
    isEditorReady: true,
    isFlipped: false,
    isFlipping: false,
    isImportingImage: false,
    isLoadingStructure: false,
    isClearing: false,
    isSyncing: false,
    isBusy: false,
    feedback: null,
    setFeedback: mocks.setFeedback,
    copyState: "idle",
    smilesDraft: "*CC*",
    smilesDraftState: "synced",
    smilesDraftError: null,
    updateSmilesDraft: mocks.updateSmilesDraft,
    flushSmilesDraft: mocks.flushSmilesDraft,
    cancelSmilesDraftSync: mocks.cancelSmilesDraftSync,
    adoptCanvasSmiles: mocks.adoptCanvasSmiles,
    clearCanvas: mocks.clearCanvas,
    loadStructure: mocks.loadStructure,
    importImageFile: mocks.importImageFile,
    syncSmilesFromCanvas: mocks.syncSmilesFromCanvas,
    syncBeforeLeave: async () => {
      await mocks.syncSmilesFromCanvas({ preserveExisting: true, quiet: true });
      return { status: "saved" as const };
    },
    toggle3D: mocks.toggle3D,
    peekCanvasState: mocks.peekCanvasState,
    captureCanvasImage: mocks.captureCanvasImage,
    resolveSmilesForSearch: mocks.resolveSmilesForSearch,
    copySmiles: mocks.copySmiles,
    ...mocks.canvasOverrides
  })
}));

vi.mock("./StructurePreview3D", () => ({
  StructurePreview3D: ({ smiles }: { smiles: string }) => (
    <div data-testid="structure-preview-3d">{smiles}</div>
  )
}));

function makeStructure(): StructureWorkspaceContext {
  return {
    smiles: "*CC*",
    setSmiles: vi.fn(),
    workspace: new StructureWorkspace("*CC*"),
    getCurrentSmiles: vi.fn().mockResolvedValue("*CC*")
  };
}

function makeAssistant(): TgAssistantSession {
  return {
    items: [],
    status: {
      enabled: false,
      configured: false,
      image: {
        supported: true,
        max_files: 2,
        max_canvas_snapshots: 1,
        max_user_upload_files: 1,
        max_bytes: 5 * 1024 * 1024,
        max_total_bytes: 10 * 1024 * 1024,
        accepted_mime_types: ["image/png", "image/jpeg", "image/webp"]
      }
    },
    guide: null,
    metadataLoading: false,
    metadataError: null,
    storageWarning: null,
    consent: "unknown",
    isStreaming: false,
    loadMetadata: vi.fn().mockResolvedValue(undefined),
    setConsent: vi.fn(),
    addDivider: vi.fn(),
    registerAdapter: vi.fn(() => vi.fn()),
    send: vi.fn().mockResolvedValue(true),
    retry: vi.fn(),
    stop: vi.fn(),
    newConversation: vi.fn(),
    rejectAction: vi.fn(),
    applyAction: vi.fn(),
    runNavigation: vi.fn()
  } as unknown as TgAssistantSession;
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.reverseOverrides = {};
  mocks.canvasOverrides = {};
  mocks.peekCanvasState.mockResolvedValue({
    smiles: "*CC*",
    canvasDirty: false,
    editorReady: true,
    viewMode: "2d",
    busy: false,
    revisionKey: "canvas-revision-1"
  });
  mocks.resolveSmilesForSearch.mockResolvedValue("*CC*");
  mocks.clearCanvas.mockResolvedValue(true);
  mocks.loadStructure.mockResolvedValue(true);
  mocks.flushSmilesDraft.mockResolvedValue(true);
  mocks.cancelSmilesDraftSync.mockResolvedValue(undefined);
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
});

describe("ReverseDesignPage production workbench", () => {
  it("reuses the structure workbench canvas inside the shared precision layout", () => {
    const view = render(
      <ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />
    );
    const title = screen.getByRole("heading", { name: "Tg 逆向设计" });

    expect(view.container.firstElementChild?.classList.contains("np-structure-workbench")).toBe(true);
    expect(view.container.firstElementChild?.classList.contains("np-precision")).toBe(true);
    expect(title.parentElement?.classList.contains("np-module-page-header")).toBe(true);
    expect(title.closest(".np-module-page-body")).toBeNull();
    expect(screen.getByRole("button", { name: "加载示例" }).getAttribute("data-workbench-tool")).toBe("load");
    expect(screen.getByRole("button", { name: "导入图片" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "清空画布" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "生成SMILES" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "3D构象" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "AI 助手" })).toBeTruthy();
    expect(document.querySelector("[data-structure-editor]")).not.toBeNull();

    // Conditions and results sit in the panel beside the canvas: no popover, no drawer.
    const panel = screen.getByRole("complementary", { name: "Tg 候选搜索" });
    expect(within(panel).getByRole("heading", { name: "搜索条件" })).toBeTruthy();
    expect((within(panel).getByRole("spinbutton", { name: /目标 Tg/ }) as HTMLInputElement).value).toBe("450");
    expect((within(panel).getByRole("spinbutton", { name: /相似度阈值/ }) as HTMLInputElement).value).toBe("0.7");
    expect((within(panel).getByRole("spinbutton", { name: /候选数量/ }) as HTMLInputElement).value).toBe("200");
    expect(within(panel).getByRole("heading", { name: /候选结果/ })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "搜索参数" })).toBeNull();
    expect(document.querySelector(".np-sw-drawer")).toBeNull();
  });

  it("reads each condition's one-line explanation as the field's description, not part of its name", () => {
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);
    const panel = screen.getByRole("complementary", { name: "Tg 候选搜索" });
    const fields = [
      [/目标 Tg/, "希望候选接近的玻璃化转变温度。"],
      [/相似度阈值/, "只保留与参考结构相似度不低于这个值的候选。"],
      [/候选数量/, "最多返回多少个候选，找够即停止搜索。"]
    ] as const;
    for (const [name, help] of fields) {
      expect(within(panel).getByRole("spinbutton", { name, description: new RegExp(help) })).toBeTruthy();
      expect(within(panel).queryByRole("spinbutton", { name: new RegExp(help) })).toBeNull();
    }
  });

  it("opens the AI assistant in the module dock, alongside the conditions and results", async () => {
    const assistant = makeAssistant();
    assistant.status = { ...assistant.status!, enabled: true, configured: true };
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);

    const trigger = screen.getByRole("button", { name: "AI 助手" });
    expect(trigger.closest(".np-module-tools")).not.toBeNull();
    expect(trigger.closest("[data-workbench-tool]")).toBeNull();
    const dock = document.querySelector(".np-tg-dock") as HTMLElement;
    expect(dock.closest(".np-module-frame")).not.toBeNull();
    expect(dock.hidden).toBe(true);

    fireEvent.click(trigger);
    expect(dock.hidden).toBe(false);
    expect(trigger.getAttribute("aria-pressed")).toBe("true");
    expect(within(dock).getByRole("heading", { level: 2, name: "AI 助手" })).toBeTruthy();
    expect(within(dock).queryByRole("tab")).toBeNull();
    expect(trigger.getAttribute("aria-controls")).toBe(dock.id);

    fireEvent.click(screen.getByRole("button", { name: "运行搜索" }));
    await waitFor(() => {
      expect(mocks.submit).toHaveBeenCalledWith({
        target_tg: 450,
        smiles: "*CC*",
        similarity_threshold: 0.7,
        candidate_size: 200
      });
    });
    expect(mocks.setFeedback).toHaveBeenCalledWith(null);
    expect(dock.hidden).toBe(false);
  });

  it("runs the search with Ctrl or Command + Enter, but not from inside the assistant", async () => {
    const assistant = makeAssistant();
    assistant.status = { ...assistant.status!, enabled: true, configured: true };
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);

    fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
    const dock = document.querySelector(".np-tg-dock") as HTMLElement;
    fireEvent.keyDown(within(dock).getByRole("textbox", { name: "发送给 AI 助手的消息" }), { key: "Enter", ctrlKey: true });
    await Promise.resolve();
    expect(mocks.submit).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByRole("spinbutton", { name: /目标 Tg/ }), { key: "Enter", metaKey: true });
    await waitFor(() => expect(mocks.submit).toHaveBeenCalledTimes(1));
  });

  it("keeps the assistant draft while the dock is closed and returns focus on Escape", async () => {
    const assistant = makeAssistant();
    assistant.status = { ...assistant.status!, enabled: true, configured: true };
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    const trigger = screen.getByRole("button", { name: "AI 助手" });
    fireEvent.click(trigger);

    const dock = document.querySelector(".np-tg-dock") as HTMLElement;
    const input = within(dock).getByRole("textbox", { name: "发送给 AI 助手的消息" }) as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "把目标 Tg 设为 420" } });
    input.focus();
    fireEvent.keyDown(input, { key: "Escape" });

    expect(dock.hidden).toBe(true);
    expect(trigger.getAttribute("aria-pressed")).toBe("false");
    await waitFor(() => expect(document.activeElement).toBe(trigger));

    fireEvent.click(trigger);
    expect((within(dock).getByRole("textbox", { name: "发送给 AI 助手的消息" }) as HTMLTextAreaElement).value)
      .toBe("把目标 Tg 设为 420");
    fireEvent.click(within(dock).getByRole("button", { name: "关闭AI 助手" }));
    expect(dock.hidden).toBe(true);
  });

  it("opens the usage help from the header, after the recording entry, in the same dock", () => {
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);

    const tools = Array.from(document.querySelectorAll<HTMLElement>(".np-module-tools [data-module-tool]"))
      .map((button) => button.dataset.moduleTool);
    expect(tools).toEqual(["assistant", "help"]);

    const help = screen.getByRole("button", { name: "使用说明" });
    // The help's own index also has an "AI 助手" entry, so address the header tool directly.
    const ai = document.querySelector<HTMLElement>('[data-module-tool="assistant"]')!;
    fireEvent.click(help);
    const dock = document.querySelector(".np-tg-dock") as HTMLElement;
    expect(dock.hidden).toBe(false);
    expect(help.getAttribute("aria-pressed")).toBe("true");
    // The header buttons choose the panel; the dock only names it.
    expect(within(dock).queryByRole("tablist")).toBeNull();
    expect(within(dock).getByRole("heading", { level: 2, name: "使用说明" })).toBeTruthy();
    expect(within(dock).getByRole("heading", { name: "搜索条件" })).toBeTruthy();
    expect(within(dock).getByRole("heading", { name: "结构信息" })).toBeTruthy();

    fireEvent.click(ai);
    expect(ai.getAttribute("aria-pressed")).toBe("true");
    expect(help.getAttribute("aria-pressed")).toBe("false");

    // Switching panels keeps the assistant mounted, so an unsent question survives a look at the help.
    fireEvent.change(within(dock).getByRole("textbox", { name: "发送给 AI 助手的消息" }), {
      target: { value: "相似度阈值该设多少？" }
    });
    fireEvent.click(help);
    expect(within(dock).queryByRole("textbox", { name: "发送给 AI 助手的消息" })).toBeNull();
    fireEvent.click(ai);
    expect((within(dock).getByRole("textbox", { name: "发送给 AI 助手的消息" }) as HTMLTextAreaElement).value)
      .toBe("相似度阈值该设多少？");

    fireEvent.click(ai);
    expect(dock.hidden).toBe(true);
  });

  it("builds a minimal current-page snapshot without database IDs, job IDs, SVG, or raw errors", async () => {
    const results = Array.from({ length: 6 }, (_, index) => ({
      rank: index + 1,
      pi_id: 9000 + index,
      polymer_smiles: `*C${index}*`,
      canonical_polym: `*C${index}*`,
      monomer_a_smiles: `A${index}`,
      monomer_b_smiles: `B${index}`,
      monomer_a_iupac: `monomer A ${index}`,
      monomer_b_iupac: `monomer B ${index}`,
      monomer_a_structure_svg: `<svg id="a-${index}" />`,
      monomer_b_structure_svg: `<svg id="b-${index}" />`,
      tg_value: 450 + index,
      tg_unit: "°C",
      tg_difference: index,
      similarity_score: 0.9 - index * 0.01,
      structure_svg: `<svg id="polymer-${index}" />`,
      knowledge_available: true
    }));
    mocks.reverseOverrides = {
      submittedRequest: {
        target_tg: 450,
        smiles: "*CC*",
        similarity_threshold: 0.7,
        candidate_size: 200
      },
      error: "postgresql://secret@internal/raw stack trace",
      data: {
        target_tg: 450,
        query_time_ms: 12,
        candidate_pool_size: 6,
        sampled_candidate_count: 6,
        total: 6,
        data_source: "pi_reverse_design",
        results
      },
      job: {
        job_id: "private-job-id",
        status: "failed",
        scanned_rows: 120,
        matched_count: 6,
        current_tg_radius: 18.5,
        best_similarity_score: 0.9,
        message: "postgresql://secret@internal/raw stack trace"
      }
    };
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];

    const context = await registered!.captureContext();
    const serialized = JSON.stringify(context);

    expect(context.result_view?.visible_candidates).toHaveLength(5);
    expect(context.error).toBe("Tg 搜索失败，请检查结构与服务状态后重试。");
    expect(serialized).not.toContain("pi_id");
    expect(serialized).not.toContain("private-job-id");
    expect(serialized).not.toContain("candidate_pool_size");
    expect(serialized).not.toContain("<svg");
    expect(serialized).not.toContain("postgresql://");
  });

  it("replaces invalid draft values with null and sends only a fixed validation reason", async () => {
    mocks.reverseOverrides = {
      request: {
        target_tg: 450,
        smiles: "",
        similarity_threshold: 9.87654321,
        candidate_size: 999
      }
    };
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];

    const context = await registered!.captureContext();

    expect(context.draft_parameters).toEqual({
      target_tg: 450,
      similarity_threshold: null,
      candidate_size: null
    });
    expect(context.validation_error).toEqual({
      field: "similarity_threshold",
      message: "相似度阈值必须在 0–1 之间。"
    });
    expect(JSON.stringify(context)).not.toContain("9.87654321");
  });

  it("expires an action when the canvas changes after its snapshot", async () => {
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];
    const snapshot = await registered!.captureContext();
    mocks.peekCanvasState.mockResolvedValue({
      smiles: "*CC*",
      canvasDirty: true,
      editorReady: true,
      viewMode: "2d",
      busy: false,
      revisionKey: "canvas-revision-2"
    });

    const result = await registered!.applyOperations(
      [{ type: "run_search" }],
      snapshot.action_context_revision
    );

    expect(result.status).toBe("expired");
    expect(mocks.resolveSmilesForSearch).not.toHaveBeenCalled();
    expect(mocks.submit).not.toHaveBeenCalled();
  });

  it("says under 运行搜索 why nothing started on an empty canvas, until a structure arrives", async () => {
    mocks.resolveSmilesForSearch.mockResolvedValue("");
    mocks.canvasOverrides = { smilesDraft: "" };
    const props = { onOpenKnowledge: vi.fn(), assistant: makeAssistant() };
    const view = render(<ReverseDesignPage structure={{ ...makeStructure(), smiles: "" }} {...props} />);

    const button = screen.getByRole("button", { name: "运行搜索" });
    fireEvent.click(button);
    const hint = await screen.findByText("请先在画板上画出参考结构，或在 SMILES 框中输入结构。");
    expect(hint.getAttribute("role")).toBe("alert");
    expect(button.getAttribute("aria-describedby")).toBe(hint.id);
    expect(mocks.submit).not.toHaveBeenCalled();
    // Said once: the SMILES box does not repeat it.
    expect(mocks.setFeedback).toHaveBeenLastCalledWith(null);

    mocks.canvasOverrides = { smilesDraft: "*CC*" };
    view.rerender(<ReverseDesignPage structure={makeStructure()} {...props} />);
    expect(screen.queryByText(/请先在画板上画出参考结构/)).toBeNull();
  });

  it("says the structure could not be submitted when one is there but resolving it fails", async () => {
    mocks.resolveSmilesForSearch.mockResolvedValue("");
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);
    fireEvent.click(screen.getByRole("button", { name: "运行搜索" }));
    expect((await screen.findByRole("alert")).textContent).toBe("结构未能提交，请检查 SMILES 后重试。");
  });

  it("moves focus to the field that is wrong when the shortcut meets invalid conditions", async () => {
    // jsdom has no layout, so scrolling the conditions into view is a no-op here.
    const scrollIntoView = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: scrollIntoView });
    mocks.reverseOverrides = {
      request: { target_tg: 450, smiles: "", similarity_threshold: 3, candidate_size: 200 }
    };
    try {
      render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);
      fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
      await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("spinbutton", { name: /相似度阈值/ })));
      expect(scrollIntoView).toHaveBeenCalled();
    } finally {
      delete (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("keeps an AI parameter patch but blocks submission when structure standardization fails", async () => {
    mocks.resolveSmilesForSearch.mockResolvedValue("");
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];
    const snapshot = await registered!.captureContext();

    const result = await registered!.applyOperations(
      [
        { type: "set_parameters", parameters: { candidate_size: 50 } },
        { type: "run_search" }
      ],
      snapshot.action_context_revision
    );

    expect(result).toMatchObject({ status: "failed" });
    expect(mocks.setRequest).toHaveBeenCalledWith({
      target_tg: 450,
      smiles: "",
      similarity_threshold: 0.7,
      candidate_size: 50
    });
    expect(mocks.submit).not.toHaveBeenCalled();
  });

  it("delegates editable SMILES to the shared Tg canvas controller", () => {
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);
    const input = screen.getByRole("textbox", { name: "SMILES 输入，自动同步到画板" });

    fireEvent.change(input, { target: { value: "C(C)O" } });

    expect(mocks.updateSmilesDraft).toHaveBeenCalledWith("C(C)O");
  });

  it("shows shared SMILES validation state and blocks structure-dependent actions", () => {
    mocks.canvasOverrides = {
      smilesDraft: "C(",
      smilesDraftState: "error",
      smilesDraftError: "SMILES 无效，原画板未修改。"
    };
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);
    const input = screen.getByRole("textbox", { name: "SMILES 输入，自动同步到画板" });

    expect((input as HTMLTextAreaElement).value).toBe("C(");
    expect(input.getAttribute("aria-invalid")).toBe("true");
    expect(screen.getByRole("alert").textContent).toContain("原画板未修改");
    expect((screen.getByRole("button", { name: "3D构象" }) as HTMLButtonElement).disabled).toBe(true);

    expect((screen.getByRole("button", { name: "运行搜索" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("uses the shared mutation guard for load, clear, sync, and image import", async () => {
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={makeAssistant()} />);

    fireEvent.click(screen.getByRole("button", { name: "加载示例" }));
    fireEvent.click(screen.getByRole("menuitem", { name: /演示 PI/ }));
    // The demo loads its folded layout first; the SMILES stays the structure.
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith(
      REVERSE_DESIGN_DEMO_SMILES,
      { molfile: expect.stringContaining("V2000") }
    ));
    fireEvent.click(screen.getByRole("button", { name: "清空画布" }));
    await waitFor(() => expect(mocks.clearCanvas).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole("button", { name: "生成SMILES" }));
    await waitFor(() => expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledOnce());

    const image = new File(["image"], "structure.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("导入结构图片"), { target: { files: [image] } });
    await waitFor(() => expect(mocks.importImageFile).toHaveBeenCalledWith(image));

    expect(mocks.cancelSmilesDraftSync).toHaveBeenCalledTimes(4);
    expect(mocks.adoptCanvasSmiles).toHaveBeenCalledTimes(4);
  });

  it("expires an AI operation as soon as the SMILES draft revision changes", async () => {
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];
    const snapshot = await registered!.captureContext();

    fireEvent.change(screen.getByRole("textbox", { name: "SMILES 输入，自动同步到画板" }), {
      target: { value: "CCC" }
    });
    const result = await registered!.applyOperations(
      [{ type: "set_structure", smiles: "CCO" }],
      snapshot.action_context_revision
    );

    expect(result.status).toBe("expired");
    expect(mocks.loadStructure).not.toHaveBeenCalled();
  });

  it("loads a confirmed AI set_structure operation through the shared canvas path", async () => {
    const assistant = makeAssistant();
    render(<ReverseDesignPage structure={makeStructure()} onOpenKnowledge={vi.fn()} assistant={assistant} />);
    await waitFor(() => expect(assistant.registerAdapter).toHaveBeenCalled());
    const registered = vi.mocked(assistant.registerAdapter).mock.calls.at(-1)?.[0];
    const snapshot = await registered!.captureContext();

    const result = await registered!.applyOperations(
      [{ type: "set_structure", smiles: "*CCO*" }],
      snapshot.action_context_revision
    );

    expect(result.status).toBe("applied");
    expect(mocks.loadStructure).toHaveBeenCalledWith("*CCO*");
    expect(mocks.setRequest).not.toHaveBeenCalled();
    expect(mocks.submit).not.toHaveBeenCalled();
  });
});
