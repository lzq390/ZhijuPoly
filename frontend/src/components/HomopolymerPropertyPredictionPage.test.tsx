import { StructureWorkspace } from "../structure/workspace";
// @vitest-environment jsdom

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { GUEST_SESSION, installSession } from "../auth/session";
import { PREDICTABLE_PROPERTIES } from "../constants/predictableProperties";
import type { StructureWorkspaceContext } from "../types";
import {
  HomopolymerPropertyPredictionPage
} from "./HomopolymerPropertyPredictionPage";
import type { StructureCanvasOwnerHandle } from "./StructureWorkbenchPage";

vi.mock("@structure-editor-engine", () => import("../test/structureEditorEngineMock"));

const mocks = vi.hoisted(() => ({
  canvasState: {
    isFlipped: false,
    smilesDraftState: "synced" as "synced" | "pending" | "syncing" | "error",
    smilesDraftError: null as string | null
  },
  loadStructure: vi.fn(),
  clearCanvas: vi.fn(),
  importImageFile: vi.fn(),
  syncSmilesFromCanvas: vi.fn(),
  resolveSmilesForSearch: vi.fn(),
  toggle3D: vi.fn(),
  copySmiles: vi.fn(),
  updateSmilesDraft: vi.fn(),
  flushSmilesDraft: vi.fn(),
  cancelSmilesDraftSync: vi.fn(),
  adoptCanvasSmiles: vi.fn(),
  handleEditorLoad: vi.fn(),
  predictSmiles: vi.fn(),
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
    setFeedback: vi.fn(),
    copyState: "idle",
    smilesDraft: structure.smiles,
    smilesDraftState: mocks.canvasState.smilesDraftState,
    smilesDraftError: mocks.canvasState.smilesDraftError,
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
    resolveSmilesForSearch: mocks.resolveSmilesForSearch,
    toggle3D: mocks.toggle3D,
    copySmiles: mocks.copySmiles
  })
}));

vi.mock("../services/api", () => ({
  predictSmiles: mocks.predictSmiles,
  fetchStructureDescriptors: mocks.fetchStructureDescriptors,
  ApiRequestError: class ApiRequestError extends Error {
    constructor(readonly status: number, message: string) { super(message); }
  }
}));

vi.mock("./StructurePreview3D", () => ({
  StructurePreview3D: ({ smiles }: { smiles: string }) => (
    <div data-testid="prediction-structure-3d">{smiles}</div>
  )
}));

function makeStructure(smiles = "*CC*"): StructureWorkspaceContext {
  return {
    smiles,
    setSmiles: vi.fn(),
    workspace: new StructureWorkspace(smiles),
    getCurrentSmiles: vi.fn().mockResolvedValue(smiles)
  };
}

function abortablePending(signal: AbortSignal) {
  return new Promise<never>((_resolve, reject) => {
    signal.addEventListener(
      "abort",
      () => reject(new DOMException("aborted", "AbortError")),
      { once: true }
    );
  });
}

function panel() {
  return screen.getByRole("complementary", { name: "性质预测" });
}

function openSelection() {
  const toggle = within(panel()).queryByRole("button", { name: "调整" });
  if (toggle) fireEvent.click(toggle);
  return panel();
}

function resultsTable() {
  return within(panel()).getAllByRole("table").at(-1)!;
}

function run() {
  fireEvent.click(within(panel()).getByRole("button", { name: /运行预测|重新预测/ }));
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.canvasState.isFlipped = false;
  mocks.canvasState.smilesDraftState = "synced";
  mocks.canvasState.smilesDraftError = null;
  mocks.loadStructure.mockResolvedValue(true);
  mocks.clearCanvas.mockResolvedValue(true);
  mocks.importImageFile.mockResolvedValue(true);
  mocks.syncSmilesFromCanvas.mockResolvedValue("*CC*");
  mocks.resolveSmilesForSearch.mockResolvedValue("*CC*");
  mocks.toggle3D.mockResolvedValue(true);
  mocks.flushSmilesDraft.mockResolvedValue(true);
  mocks.cancelSmilesDraftSync.mockResolvedValue(undefined);
  mocks.predictSmiles.mockResolvedValue({
    predictions: { "Glass transition temperature": 123.456 },
    query_time_ms: 12.3
  });
  mocks.fetchStructureDescriptors.mockResolvedValue({
    canonical_smiles: "*CC*", formula: "C2H4", molecular_weight: 28.054, heavy_atom_count: 2,
    attachment_point_count: 2, ring_count: 0, aromatic_ring_count: 0, rotatable_bond_count: 1,
    hbond_donor_count: 0, hbond_acceptor_count: 0, heteroatom_count: 0, tpsa: 0, fraction_csp3: 1
  });
});

afterEach(() => cleanup());

describe("HomopolymerPropertyPredictionPage", () => {
  it("结构画板与常驻任务面板并排，运行前展开九项性质选择并列出占位结果", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);

    expect(screen.getByRole("heading", { name: "均聚物性质预测" })).toBeTruthy();
    expect(screen.getByTitle("均聚物性质预测结构编辑器")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "预测参数" })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(within(panel()).getByText("全部 9 项性质")).toBeTruthy();
    expect(within(panel()).getByRole("button", { name: "运行预测" })).toBeTruthy();
    expect(within(panel()).getAllByText("—")).toHaveLength(9);

    const checkboxes = within(panel()).getAllByRole("checkbox") as HTMLInputElement[];
    expect(checkboxes).toHaveLength(9);
    expect(checkboxes.every((checkbox) => checkbox.checked)).toBe(true);
    expect(within(panel()).getByRole("button", { name: "收起" }).getAttribute("aria-expanded")).toBe("true");
  });

  it("首次成功运行后收起性质选择，之后可再展开", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    await waitFor(() => expect(within(resultsTable()).getByText("123")).toBeTruthy());
    expect(within(panel()).queryAllByRole("checkbox")).toHaveLength(0);
    fireEvent.click(within(panel()).getByRole("button", { name: "调整" }));
    expect(within(panel()).getAllByRole("checkbox")).toHaveLength(9);
  });

  it("支持清空、分组和全选，并以固定顺序提交所选性质", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    const editor = openSelection();

    fireEvent.click(within(editor).getByRole("button", { name: "清空" }));
    expect(within(editor).getByText("未选择性质")).toBeTruthy();
    expect((within(editor).getByRole("button", { name: "运行预测" }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(within(editor).getAllByRole("button", { name: "选择本组" })[0]);
    expect(within(editor).getByText("已选 4 / 9 项")).toBeTruthy();
    // While open, the tiles show which ones; the collapsed bar names a partial selection.
    expect(within(editor).queryByText("Tg、Tm、Td、失重率")).toBeNull();
    fireEvent.click(within(editor).getByRole("button", { name: "收起" }));
    expect(within(panel()).getByText("Tg、Tm、Td、失重率")).toBeTruthy();
    fireEvent.click(within(panel()).getByRole("button", { name: "调整" }));
    fireEvent.click(within(editor).getByRole("button", { name: "全选" }));
    run();

    await waitFor(() => expect(mocks.predictSmiles).toHaveBeenCalledOnce());
    expect(mocks.predictSmiles).toHaveBeenCalledWith(
      { smiles: "*CC*", properties: [...PREDICTABLE_PROPERTIES] },
      expect.any(AbortSignal)
    );
    expect(screen.queryByRole("button", { name: "全选" })).toBeNull();
  });

  it.each(["CCO", "*CC*"])("兼容结构 %s 且将缺失性质明确标记为未返回", async (smiles) => {
    mocks.resolveSmilesForSearch.mockResolvedValue(smiles);
    render(<HomopolymerPropertyPredictionPage structure={makeStructure(smiles)} />);
    run();

    expect(await screen.findByText("123")).toBeTruthy();
    expect(within(document.querySelector(".np-hp-results") as HTMLElement).getAllByText("未返回")).toHaveLength(8);
    expect(screen.getByText("12.3 ms")).toBeTruthy();
    expect(mocks.predictSmiles).toHaveBeenCalledWith(
      expect.objectContaining({ smiles }),
      expect.any(AbortSignal)
    );
  });

  it("空画板不提交并在运行按钮下提示先画结构", async () => {
    mocks.resolveSmilesForSearch.mockResolvedValue("");
    render(<HomopolymerPropertyPredictionPage structure={makeStructure("")} />);
    run();

    await waitFor(() => expect(mocks.resolveSmilesForSearch).toHaveBeenCalledOnce());
    expect(mocks.predictSmiles).not.toHaveBeenCalled();
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByText(/请先在左侧画出结构/)).toBeTruthy();
  });

  it("SMILES 无法解析时禁用运行，按钮下写明原因，快捷键也不提交", async () => {
    mocks.canvasState.smilesDraftState = "error";
    mocks.canvasState.smilesDraftError = "结构未能同步到画板，请检查 SMILES 或编辑器状态。";
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);

    const button = within(panel()).getByRole("button", { name: /运行预测/ }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    const hint = within(panel()).getByRole("alert");
    expect(hint.textContent).toBe("结构未能同步到画板，请检查 SMILES 或编辑器状态。");
    expect(button.getAttribute("aria-describedby")).toBe(hint.id);
    expect(screen.queryByText(/请先在左侧画出结构/)).toBeNull();

    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mocks.resolveSmilesForSearch).not.toHaveBeenCalled();
    expect(mocks.predictSmiles).not.toHaveBeenCalled();
  });

  it("显示后端错误，并能就地重试", async () => {
    mocks.predictSmiles.mockRejectedValueOnce(new Error("prediction service is disabled"));
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();

    expect(await screen.findByText("prediction service is disabled")).toBeTruthy();
    // Untranslated service messages come with a plain explanation and a next step.
    expect(screen.getByText(/预测服务没有返回结果/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    expect(await screen.findByText("123")).toBeTruthy();
    expect(mocks.predictSmiles).toHaveBeenCalledTimes(2);
    expect(screen.queryByText("prediction service is disabled")).toBeNull();
  });

  it("加载中允许重新提交并取消旧请求", async () => {
    const signals: AbortSignal[] = [];
    mocks.predictSmiles
      .mockImplementationOnce((_payload, signal: AbortSignal) => {
        signals.push(signal);
        return abortablePending(signal);
      })
      .mockImplementationOnce((_payload, signal: AbortSignal) => {
        signals.push(signal);
        return Promise.resolve({
          predictions: { "Glass transition temperature": 222 },
          query_time_ms: 2
        });
      });
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);

    run();
    await waitFor(() => expect(signals).toHaveLength(1));
    fireEvent.click(await within(panel()).findByRole("button", { name: "重新预测" }));

    await waitFor(() => expect(signals).toHaveLength(2));
    expect(signals[0].aborted).toBe(true);
    expect(await screen.findByText("222")).toBeTruthy();
    expect(screen.queryByText(/第 2 次运行/)).toBeNull();
  });

  it("第二次运行后自动与上次结果对比，可切换为不对比", async () => {
    mocks.predictSmiles
      .mockResolvedValueOnce({ predictions: { "Glass transition temperature": 100 }, query_time_ms: 5 })
      .mockResolvedValueOnce({ predictions: { "Glass transition temperature": 150 }, query_time_ms: 6 });
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    expect(await screen.findByText("100")).toBeTruthy();
    expect(screen.queryByRole("columnheader", { name: "变化" })).toBeNull();

    run();
    expect(await screen.findByText(/第 2 次运行/)).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "对比" })).toBeTruthy();
    const delta = within(resultsTable()).getByText("+50");
    expect(delta.classList.contains("is-large")).toBe(true);
    expect(delta.classList.contains("is-up")).toBe(true);
    // Readout scale for Tg (-150–450 °C): this run at 50 %, the compared run's ring at 41.7 %.
    const scale = delta.closest("tr")!.querySelector(".np-hp-scale")!;
    expect(scale.getAttribute("aria-hidden")).toBe("true");
    expect((scale.querySelector(".np-hp-scale__mark:not(.is-previous)") as HTMLElement).style.left).toBe("50%");
    expect((scale.querySelector(".np-hp-scale__mark.is-previous") as HTMLElement).style.left).toBe("41.7%");

    const picker = screen.getByRole("button", { name: /^对比：第 1 次运行/ });
    expect(picker.getAttribute("aria-haspopup")).toBe("menu");
    fireEvent.click(picker);
    const menu = screen.getByRole("menu", { name: "选择对比的运行" });
    const choices = within(menu).getAllByRole("menuitemradio");
    expect(choices.map((choice) => choice.getAttribute("aria-checked"))).toEqual(["false", "true"]);
    expect(document.activeElement).toBe(choices[1]);
    fireEvent.keyDown(choices[1], { key: "ArrowUp" });
    expect(document.activeElement).toBe(choices[0]);
    fireEvent.click(choices[0]);
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement?.getAttribute("aria-label")).toBe("对比：不对比");
    expect(screen.queryByRole("columnheader", { name: "变化" })).toBeNull();
    expect(within(resultsTable()).getByText("150")).toBeTruthy();
  });

  it("结构变化后保留上次结果并显示提交结构", async () => {
    const structure = makeStructure("*CC*");
    const view = render(<HomopolymerPropertyPredictionPage structure={structure} />);
    run();
    await screen.findByText("123");
    expect(screen.queryByText("提交结构")).toBeNull();

    view.rerender(
      <HomopolymerPropertyPredictionPage structure={{ ...structure, smiles: "CCO" }} />
    );
    expect(screen.getByText(/当前结构或性质选择已变化/)).toBeTruthy();
    expect(screen.getByText("*CC*")).toBeTruthy();
  });

  it("性质选择变化后保留提交快照与旧结果", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    await screen.findByText("123");

    const editor = openSelection();
    fireEvent.click(within(editor).getByRole("checkbox", { name: /玻璃化转变温度/ }));
    fireEvent.click(within(editor).getByRole("button", { name: "收起" }));

    expect(screen.getByText(/当前结构或性质选择已变化/)).toBeTruthy();
    expect(screen.getByText("123")).toBeTruthy();
    expect(within(document.querySelector(".np-hp-results") as HTMLElement).getAllByText("未返回")).toHaveLength(8);
  });

  it("导出菜单可复制制表符分隔的结果表", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    await screen.findByText("123");

    fireEvent.click(screen.getByRole("button", { name: "导出" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "复制表格" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledOnce());
    const text = writeText.mock.calls[0][0] as string;
    expect(text.split("\n")[0]).toBe("property_key\tproperty\tunit\tvalue\tsmiles");
    expect(text).toContain("Glass transition temperature\t玻璃化转变温度\t°C\t123.456\t*CC*");
    expect(await screen.findByText("已复制，可粘贴到表格")).toBeTruthy();
  });

  it("Ctrl+Enter 在页面内运行预测", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    fireEvent.keyDown(screen.getByLabelText("SMILES 输入，自动同步到画板"), { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(mocks.predictSmiles).toHaveBeenCalledOnce());
  });

  it("空画板显示示例，点击示例经由画板写入结构", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure("")} />);
    const examples = screen.getByRole("list", { name: "示例结构" });
    fireEvent.click(within(examples).getByRole("button", { name: /PS/ }));
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith("*CC(*)c1ccccc1"));
    expect(mocks.cancelSmilesDraftSync).toHaveBeenCalled();
  });

  it("有结构时不显示示例", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure("*CC*")} />);
    expect(screen.queryByRole("list", { name: "示例结构" })).toBeNull();
  });

  it("本次会话的运行可恢复较早的结构与结果", async () => {
    mocks.resolveSmilesForSearch.mockResolvedValueOnce("*CC*").mockResolvedValueOnce("CCO");
    mocks.predictSmiles
      .mockResolvedValueOnce({ predictions: { "Glass transition temperature": 100 }, query_time_ms: 5 })
      .mockResolvedValueOnce({ predictions: { "Glass transition temperature": 150 }, query_time_ms: 6 });
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    await waitFor(() => expect(within(resultsTable()).getByText("100")).toBeTruthy());
    expect(screen.queryByRole("heading", { name: "本次会话的运行" })).toBeNull();
    run();
    expect(await screen.findByRole("heading", { name: "本次会话的运行" })).toBeTruthy();

    const runs = screen.getByRole("heading", { name: "本次会话的运行" }).closest("section")!;
    const [current, earlier] = within(runs).getAllByRole("button");
    expect(current.getAttribute("aria-current")).toBe("true");
    fireEvent.click(earlier);

    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith("*CC*"));
    expect(within(resultsTable()).getByText("100")).toBeTruthy();
    expect(screen.getByText(/第 1 次运行/)).toBeTruthy();
  });

  it("最多保留 10 次运行，第 N 次运行按本次会话的实际次数编号", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    for (let index = 1; index <= 11; index += 1) {
      mocks.predictSmiles.mockResolvedValueOnce({ predictions: { "Glass transition temperature": index }, query_time_ms: 1 });
      run();
      await waitFor(() => expect(within(resultsTable()).getByText(String(index))).toBeTruthy());
    }
    expect(screen.getByText("第 11 次运行")).toBeTruthy();
    const runs = screen.getByRole("heading", { name: "本次会话的运行" }).closest("section")!;
    expect(within(runs).getAllByRole("button")).toHaveLength(10);
    fireEvent.click(screen.getByRole("button", { name: /^对比：/ }));
    // 不对比 plus the nine other runs kept in this session.
    expect(within(screen.getByRole("menu", { name: "选择对比的运行" })).getAllByRole("menuitemradio")).toHaveLength(10);
  });

  it("使用说明在辅助栏打开，Escape 关闭并把焦点还给入口", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    const trigger = screen.getByRole("button", { name: "使用说明" });
    fireEvent.click(trigger);
    expect(trigger.getAttribute("aria-pressed")).toBe("true");
    const panel = screen.getByRole("region", { name: "使用说明" });
    expect(within(panel).getByRole("heading", { name: "运行与对比" })).toBeTruthy();
    expect(screen.getByRole("heading", { level: 2, name: "使用说明" })).toBeTruthy();
    expect(screen.queryByRole("tablist")).toBeNull();

    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Escape" });
    expect(screen.queryByRole("region", { name: "使用说明" })).not.toBeNull();
    const close = screen.getByRole("button", { name: "关闭使用说明" });
    close.focus();
    fireEvent.keyDown(close, { key: "Escape" });
    expect(screen.queryByRole("region", { name: "使用说明" })).toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  });

  it("画板下方显示结构信息，说明入口打开使用说明里的对应段落", async () => {
    installSession({
      authenticated: true,
      user: { id: "member", username: "member", must_change_password: false },
      session_id: "session-member",
      csrf_token: "fixture",
      capabilities: {},
      account_type: "member"
    });
    mocks.fetchStructureDescriptors.mockResolvedValue({
      canonical_smiles: "*CC*", formula: "C2H4", molecular_weight: 28.054, heavy_atom_count: 2,
      attachment_point_count: 2, ring_count: 0, aromatic_ring_count: 0, rotatable_bond_count: 1,
      hbond_donor_count: 0, hbond_acceptor_count: 0, heteroatom_count: 0, tpsa: 0, fraction_csp3: 1
    });
    try {
      render(<HomopolymerPropertyPredictionPage structure={makeStructure("*CC* |$star_e;;;star_e$|")} />);
      expect(await screen.findByRole("button", { name: "分子量 28.1 g/mol" })).toBeTruthy();
      const facts = screen.getByRole("region", { name: "结构信息" });
      expect(within(facts).getByRole("button", { name: "连接点 2" })).toBeTruthy();
      expect(mocks.fetchStructureDescriptors).toHaveBeenCalledTimes(1);

      fireEvent.click(within(facts).getByRole("button", { name: "结构信息说明" }));
      const help = screen.getByRole("region", { name: "使用说明" });
      const section = within(help).getByRole("heading", { name: "结构信息" }).closest("section")!;
      expect(section.textContent).toContain("不是模型预测值");
      expect(section.textContent).toContain("可旋转键");
    } finally {
      installSession(GUEST_SESSION);
    }
  });

  it("画板视图用 2D / 3D 分段切换，当前视图处于按下状态", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    const view = screen.getByRole("group", { name: "画板视图" });
    expect(within(view).getByRole("button", { name: "2D画布" }).getAttribute("aria-pressed")).toBe("true");
    expect(within(view).getByRole("button", { name: "3D构象" }).getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(within(view).getByRole("button", { name: "2D画布" }));
    expect(mocks.toggle3D).not.toHaveBeenCalled();
  });

  it("键盘可跳过画板工具，工具栏焦点顺序与显示顺序一致", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    expect(screen.getByLabelText("导入结构图片").getAttribute("tabindex")).toBe("-1");
    const toolbar = screen.getByRole("banner", { name: "结构工作台工具栏" });
    expect(within(toolbar).getAllByRole("button").at(-1)?.textContent).toContain("清空画布");

    const skip = screen.getByRole("navigation", { name: "跳过画板工具" });
    fireEvent.click(within(skip).getByRole("link", { name: "跳到 SMILES 输入" }));
    expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "SMILES 输入，自动同步到画板" }));
    fireEvent.click(within(skip).getByRole("link", { name: "跳到预测设置" }));
    expect(panel().contains(document.activeElement)).toBe(true);
  });

  it("AI 助手在辅助栏打开，与使用说明共用一个辅助栏", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    const ai = screen.getByRole("button", { name: "AI 助手" });
    const help = screen.getByRole("button", { name: "使用说明" });

    fireEvent.click(ai);
    expect(ai.getAttribute("aria-pressed")).toBe("true");
    const panel = screen.getByRole("region", { name: "AI 助手" });
    expect(within(panel).getByText(/AI 助手暂未开放。在这里输入的问题只留在本页/)).toBeTruthy();
    expect(within(panel).getByRole("textbox", { name: "发送给 AI 助手的消息" })).toBeTruthy();

    fireEvent.click(help);
    expect(ai.getAttribute("aria-pressed")).toBe("false");
    expect(help.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByRole("region", { name: "使用说明" })).toBeTruthy();

    fireEvent.click(ai);
    expect(ai.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(ai);
    expect(screen.queryByRole("region", { name: "AI 助手" })).toBeNull();
  });

  it("AI 助手界面预览：建议问题、附带上下文与清空对话都只在本页完成", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    run();
    await waitFor(() => expect(within(resultsTable()).getByText("123")).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "AI 助手" }));
    const panel = screen.getByRole("region", { name: "AI 助手" });

    expect(within(panel).getByLabelText("AI 可读取的页面内容").textContent).toContain("1 项预测结果");
    fireEvent.click(within(panel).getByLabelText("附带当前页面"));
    fireEvent.click(within(panel).getByRole("button", { name: "解释这次的预测结果" }));

    const log = within(panel).getByRole("log", { name: "对话" });
    expect(within(log).getByText("解释这次的预测结果")).toBeTruthy();
    expect(within(log).getByText("AI 助手暂未开放，还不能回答问题。")).toBeTruthy();
    expect(mocks.predictSmiles).toHaveBeenCalledOnce();

    const input = within(panel).getByRole("textbox", { name: "发送给 AI 助手的消息" });
    fireEvent.change(input, { target: { value: "Tm 为什么这么高？" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(within(log).getByText("Tm 为什么这么高？")).toBeTruthy();
    expect((input as HTMLTextAreaElement).value).toBe("");

    fireEvent.click(within(panel).getByRole("button", { name: "清空对话" }));
    expect(within(log).queryByText("Tm 为什么这么高？")).toBeNull();
    expect(within(panel).getByRole("button", { name: "解释这次的预测结果" })).toBeTruthy();
  });

  it("没有结构时不显示“用这个结构继续”", () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure("")} onOpenModule={vi.fn()} />);
    expect(screen.queryByRole("navigation", { name: "用这个结构继续" })).toBeNull();
  });

  it("用这个结构继续跳转到相关模块", () => {
    const onOpenModule = vi.fn();
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} onOpenModule={onOpenModule} />);
    const relay = screen.getByRole("navigation", { name: "用这个结构继续" });
    fireEvent.click(within(relay).getByRole("button", { name: "相似性探索" }));
    expect(onOpenModule).toHaveBeenCalledWith("explorer");
  });

  it("首次切换 3D 时才挂载三维预览", async () => {
    render(<HomopolymerPropertyPredictionPage structure={makeStructure()} />);
    expect(screen.queryByTestId("prediction-structure-3d")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "3D构象" }));
    await waitFor(() => expect(mocks.toggle3D).toHaveBeenCalledOnce());
    expect(await screen.findByTestId("prediction-structure-3d")).toBeTruthy();
  });

  it("示例菜单载入所选结构并暴露离页静默同步句柄", async () => {
    const ref = createRef<StructureCanvasOwnerHandle>();
    render(<HomopolymerPropertyPredictionPage ref={ref} structure={makeStructure()} />);
    const trigger = screen.getByRole("button", { name: "加载示例" });
    expect(trigger.getAttribute("aria-haspopup")).toBe("menu");
    fireEvent.click(trigger);
    const menu = screen.getByRole("menu", { name: "示例结构" });
    expect(within(menu).getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "PE聚乙烯", "PS聚苯乙烯", "PMMA聚甲基丙烯酸甲酯", "PI聚酰亚胺 PMDA-ODA"
    ]);
    fireEvent.click(within(menu).getByRole("menuitem", { name: /PS/ }));
    await waitFor(() => expect(mocks.loadStructure).toHaveBeenCalledWith("*CC(*)c1ccccc1"));
    expect(screen.queryByRole("menu")).toBeNull();

    await ref.current?.syncBeforeLeave();
    expect(mocks.syncSmilesFromCanvas).toHaveBeenCalledWith({ preserveExisting: true, quiet: true });
  });
});
