// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { installSession, retireSession } from "../../auth/session";
import { observeUsageEnabled } from "../../auth/usageAdmission";
import { streamAssistantRequest } from "../../services/assistantStream";
import { getWorkbenchAssistantStatus, type WorkbenchAssistantAdapter, type WorkbenchPageContext } from "../../services/workbenchAssistant";
import { WorkbenchAssistantPanel } from "./WorkbenchAssistantPanel";

vi.mock("../../services/assistantStream", () => ({ streamAssistantRequest: vi.fn() }));
vi.mock("../../services/workbenchAssistant", async importOriginal => ({
  ...await importOriginal<typeof import("../../services/workbenchAssistant")>(), getWorkbenchAssistantStatus: vi.fn()
}));
vi.mock("../../services/api", async importOriginal => ({
  ...await importOriginal<typeof import("../../services/api")>(),
  fetchStructure2D: vi.fn(async () => ({ structure_svg: "<svg/>" }))
}));

const snapshot: WorkbenchPageContext = {
  type: "structure_workbench", version: 1, captured_at: "2026-12-09T12:00:00Z", action_context_revision: "revision-1",
  structure: { smiles: "*CC*", canvas_dirty: false, editor_ready: true, view_mode: "2d", busy: false, draft_state: "synced" }
};
function setup() {
  const adapter: WorkbenchAssistantAdapter = {
    captureContext: vi.fn(async () => ({ context: snapshot, canvasImage: new Blob(["test"], { type: "image/png" }) })),
    applyStructure: vi.fn(async () => ({ status: "applied" as const, undoRevision: "revision-2" })),
    undo: vi.fn(async () => ({ status: "applied" as const })), navigate: vi.fn(async () => ({ status: "applied" as const }))
  };
  const view = (active: boolean) => <WorkbenchAssistantPanel canvasState="connections" active={active} open adapter={adapter} onClose={() => {}} />;
  const ui = render(view(true));
  return { adapter, hide: () => ui.rerender(view(false)), show: () => ui.rerender(view(true)) };
}
function ask(text = "请解释结构") {
  fireEvent.change(screen.getByRole("textbox"), { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
}
const done = { event: "done", data: { message: "回答" } };
const change = { event: "action_proposal", data: { basis_revision: "revision-1", requires_confirmation: true,
  operations: [{ type: "set_structure", smiles: "*CO*" }], message: "增加氧原子" } };
beforeEach(() => {
  sessionStorage.clear(); vi.clearAllMocks();
  vi.mocked(streamAssistantRequest).mockReset();
  Object.defineProperties(URL, {
    createObjectURL: { configurable: true, value: vi.fn(() => "blob:workbench-reference") },
    revokeObjectURL: { configurable: true, value: vi.fn() }
  });
  installSession({ authenticated: true, user: { id: "member", username: "member", must_change_password: false },
    session_id: "test-session", csrf_token: "csrf", capabilities: {}, account_type: "member" });
  vi.mocked(getWorkbenchAssistantStatus).mockResolvedValue({ enabled: true, configured: true, image: {
    supported: true, max_files: 2, max_canvas_snapshots: 1, max_user_upload_files: 1,
    max_bytes: 5000000, max_total_bytes: 10000000, accepted_mime_types: ["image/png", "image/jpeg", "image/webp"]
  } });
});
afterEach(() => { cleanup(); retireSession(); vi.unstubAllGlobals(); });

const operationId = "00000000-0000-4000-8000-000000000001";
const pending = () => JSON.parse(sessionStorage.getItem("nexpoly.usage.pending.v1")!).entries;
async function meteredError(code: string, receipt = operationId, usageState?: string) {
  const service = await vi.importActual<typeof import("../../services/assistantStream")>("../../services/assistantStream");
  vi.mocked(streamAssistantRequest).mockImplementation(service.streamAssistantRequest);
  observeUsageEnabled({ enabled: true });
  const headers = new Headers({ "Content-Type": "text/event-stream", "X-Usage-Operation-ID": operationId });
  if (usageState) headers.set("X-Usage-State", usageState);
  const fetcher = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response("event: error\ndata: " + JSON.stringify({ code, operation_id: receipt }) + "\n\n", { headers }))
    .mockResolvedValueOnce(new Response('event: done\ndata: {"message":"回答"}\n\n', { headers: { "Content-Type": "text/event-stream" } }));
  vi.stubGlobal("fetch", fetcher);
  return fetcher;
}

describe("结构工作台助手", () => {
  it("显示与 Tg 相同的欢迎区、输入栏和富文本消息，省略使用说明", async () => {
    setup();
    const log = screen.getByRole("log", { name: "结构助手对话" });
    expect(within(log).getByRole("heading", { name: /你好，.*今天想一起研究什么/ })).toBeTruthy();
    expect(within(log).getAllByRole("button")).toHaveLength(3);
    expect(screen.queryByText(/使用说明|使用指南/)).toBeNull();
    const inputActions = screen.getByRole("button", { name: "上传图片给 AI 分析" }).closest(".tg-assistant-input-actions");
    expect(inputActions).toBeTruthy();
    expect(inputActions?.contains(screen.getByRole("button", { name: "发送消息" }))).toBe(true);
    const input = screen.getByRole("textbox");
    const question = "结构 SMILES 里的星号通常怎样表示连接点？";
    fireEvent.click(within(log).getByRole("button", { name: question }));
    expect((input as HTMLTextAreaElement).value).toBe(question);

    vi.mocked(streamAssistantRequest).mockImplementationOnce(async (_, __, emit) => {
      emit({ event: "done", data: { message: "**醇羟基**可用 `CO` 表示。" } });
    });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter", isComposing: true });
    fireEvent.compositionEnd(input);
    expect(streamAssistantRequest).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Enter" });
    expect((await within(log).findByText("醇羟基")).tagName).toBe("STRONG");
    expect(within(log).getByText("CO").tagName).toBe("CODE");
    fireEvent.click(screen.getByRole("button", { name: "清空当前对话（不可恢复）" }));
    expect(within(log).queryByText("醇羟基")).toBeNull();
    expect(within(log).getByRole("heading", { name: /你好，/ })).toBeTruthy();
  });

  it("预览并独立发送参考图时保留画板授权选择", async () => {
    vi.mocked(streamAssistantRequest).mockImplementationOnce(async (_, __, emit) => emit(done));
    const { adapter } = setup();
    const image = new File(["reference"], "only-image.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("上传参考图片"), { target: { files: [image] } });
    expect(screen.getByRole("img", { name: "待发送图片预览" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
    await screen.findByText("回答");
    const call = vi.mocked(streamAssistantRequest).mock.calls[0];
    expect(call[1].messages.at(-1)).toEqual({ role: "user", content: "请分析这张图片" });
    expect(call[1].page_context).toBeUndefined();
    expect(call[4]).toMatchObject({ userImage: image });
    expect(adapter.captureContext).not.toHaveBeenCalled();
    expect(screen.queryByRole("img", { name: "待发送图片预览" })).toBeNull();
  });

  it("默认纯文本，含有越权建议的事件仍不会读取或修改画板", async () => {
    vi.mocked(streamAssistantRequest).mockImplementation(async (_, __, emit) => {
      emit(change); emit({ event: "navigation", data: { target: "databaseQuery" } }); emit(done);
    });
    const { adapter } = setup(); ask();
    await screen.findByText("回答");
    expect(adapter.captureContext).not.toHaveBeenCalled();
    expect(vi.mocked(streamAssistantRequest).mock.calls[0][1]).not.toHaveProperty("page_context");
    expect(screen.queryByText("应用候选结构")).toBeNull();
    expect(screen.queryByText("前往数据库查询")).toBeNull();
  });
  it("一次勾选附带画板二维图和 SMILES，另选参考图，确认替换后才能撤销", async () => {
    vi.mocked(streamAssistantRequest).mockImplementation(async (_, __, emit) => { emit(change); emit(done); });
    const { adapter } = setup();
    fireEvent.click(screen.getByLabelText("附带画板二维图（含 SMILES）"));
    expect(screen.getByRole("button", { name: "画板结构里共有几个星号连接点？" })).toBeTruthy();
    const image = new File(["reference"], "ref.png", { type: "image/png" });
    fireEvent.change(screen.getByLabelText("上传参考图片"), { target: { files: [image] } });
    ask("将碳链替换为含氧结构");
    await screen.findByTestId("workbench-structure-proposal");
    expect(adapter.captureContext).toHaveBeenCalledWith(expect.any(AbortSignal));
    const call = vi.mocked(streamAssistantRequest).mock.calls[0];
    expect(call[1].page_context).toEqual(snapshot);
    expect(call[4]?.userImage).toBe(image); expect(call[4]?.canvasImage).toBeInstanceOf(Blob);
    expect(screen.getByTestId("workbench-original-smiles").textContent).toBe("*CC*");
    expect(screen.getByTestId("workbench-candidate-smiles").textContent).toBe("*CO*");
    expect(adapter.applyStructure).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText("应用候选结构"));
    fireEvent.click(await screen.findByText("撤销此次替换"));
    await screen.findByText("已撤销");
    expect(adapter.applyStructure).toHaveBeenCalledWith("*CO*", "revision-1", expect.any(AbortSignal));
    expect(adapter.undo).toHaveBeenCalledWith("revision-2", expect.any(AbortSignal));
    expect(JSON.stringify(sessionStorage)).not.toContain("ref.png");
  });
  it("显式重试复用本次原始请求、图像和用量标识", async () => {
    vi.mocked(streamAssistantRequest).mockRejectedValueOnce(new Error("服务暂不可用")).mockImplementationOnce(async (_, __, emit) => emit(done));
    const { adapter } = setup(); fireEvent.click(screen.getByLabelText("附带画板二维图（含 SMILES）")); ask();
    fireEvent.click(await screen.findByText("重试原请求")); await screen.findByText("回答");
    const [first, second] = vi.mocked(streamAssistantRequest).mock.calls;
    expect(first[5]).toBeTruthy(); expect(second[5]).toBe(first[5]); expect(second[1]).toBe(first[1]);
    expect(first[4]?.canvasImage).toBeInstanceOf(Blob);
    expect(second[4]?.canvasImage).toBe(first[4]?.canvasImage);
    expect(adapter.captureContext).toHaveBeenCalledTimes(1);
  });
  it("已释放的拥塞请求允许回填问题，确认发送后才生成新键和新画板快照", async () => {
    const fetcher = await meteredError("workbench_capacity_released");
    const { adapter } = setup();
    fireEvent.click(screen.getByLabelText("附带画板二维图（含 SMILES）"));
    fireEvent.change(screen.getByLabelText("上传参考图片"), {
      target: { files: [new File(["reference"], "ref.png", { type: "image/png" })] }
    });
    ask();
    await screen.findByText(/未扣次数.*重新提交.*参考图.*重新选择/);
    expect(screen.queryByText("重试原请求")).toBeNull();
    expect(pending()).toHaveLength(0);
    const refill = screen.getByRole("button", { name: "填入原问题" });
    const input = screen.getByRole("textbox") as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: "正在编辑的新问题" } });
    fireEvent.click(refill);
    expect(input.value).toBe("正在编辑的新问题");
    fireEvent.change(input, { target: { value: "" } });
    fireEvent.click(refill);
    expect(input.value).toBe("请解释结构");
    expect(fetcher).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
    await screen.findByText("回答");
    const [first, second] = fetcher.mock.calls.map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"));
    expect(first).toBeTruthy(); expect(second).toBeTruthy(); expect(second).not.toBe(first);
    expect(adapter.captureContext).toHaveBeenCalledTimes(2);
    expect(vi.mocked(streamAssistantRequest).mock.calls[1][4]?.userImage).toBeUndefined();
    expect(pending()).toHaveLength(0);
  });
  it.each([
    ["admission_error", operationId, undefined],
    ["assistant_failed", operationId, undefined],
    ["workbench_capacity_released", "wrong-receipt", undefined],
    ["workbench_capacity_released", operationId, "unknown"]
  ])("回执不足时保留原键重试 %s %s %s", async (code, receipt, state) => {
    const fetcher = await meteredError(code, receipt, state);
    setup(); ask();
    const retry = await screen.findByText("重试原请求");
    expect(screen.queryByText("填入原问题")).toBeNull();
    expect(screen.queryByText(/未扣次数/)).toBeNull();
    expect(pending()).toHaveLength(1);
    fireEvent.click(retry);
    await screen.findByText("回答");
    const [first, second] = fetcher.mock.calls.map(([, init]) => new Headers(init?.headers).get("Idempotency-Key"));
    expect(first).toBeTruthy(); expect(second).toBe(first);
    expect(pending()).toHaveLength(0);
  });
  it("切号后不恢复原会话文本、草稿和图片，忽略旧请求的迟到建议", async () => {
    let finish!: () => void;
    vi.mocked(streamAssistantRequest)
      .mockImplementationOnce(async (_, __, emit) => emit(done))
      .mockImplementationOnce(async (_, __, emit) => {
        await new Promise<void>(resolve => { finish = resolve; });
        emit(change);
        emit({ event: "done", data: { message: "旧账号迟到回复" } });
      })
      .mockImplementationOnce(async (_, __, emit) => emit(done));
    setup();
    ask("旧账号历史");
    await screen.findByText("回答");
    fireEvent.click(screen.getByLabelText("附带画板二维图（含 SMILES）"));
    fireEvent.change(screen.getByLabelText("上传参考图片"), {
      target: { files: [new File(["A"], "a.png", { type: "image/png" })] }
    });
    ask("旧账号提问");
    await waitFor(() => expect(streamAssistantRequest).toHaveBeenCalledTimes(2));
    const oldRequest = vi.mocked(streamAssistantRequest).mock.calls[1];
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "旧账号草稿" } });
    act(() => retireSession());
    expect(oldRequest[3].aborted).toBe(true);
    cleanup();
    installSession({ authenticated: true, user: { id: "member-b", username: "member-b", must_change_password: false },
      session_id: "session-b", csrf_token: "csrf-b", capabilities: {}, account_type: "member" });
    setup();
    await act(async () => { finish(); });
    expect(screen.queryByText(/旧账号/)).toBeNull();
    expect((screen.getByRole("textbox") as HTMLTextAreaElement).value).toBe("");
    expect(screen.queryByText("应用候选结构")).toBeNull();
    ask("新账号提问");
    await screen.findByText("回答");
    const next = vi.mocked(streamAssistantRequest).mock.calls[2];
    expect(next[1]).toEqual({ messages: [{ role: "user", content: "新账号提问" }] });
    expect(next[4]?.canvasImage).toBeUndefined();
    expect(next[4]?.userImage).toBeUndefined();
    expect(next[5]).not.toBe(oldRequest[5]);
    expect(JSON.stringify(sessionStorage)).not.toContain("旧账号");
  });
  it("离页期间的迟到事件不显示或执行，文本历史在同账号的重新挂载后可用", async () => {
    let finish: () => void = () => {};
    vi.mocked(streamAssistantRequest).mockImplementationOnce(async (_, __, emit) => emit(done)).mockImplementationOnce(async (_, __, emit) => {
      await new Promise<void>(resolve => { finish = resolve; }); emit(change); emit({ event: "done", data: { message: "迟到消息" } });
    });
    const { hide, show } = setup(); ask("第一轮"); await screen.findByText("回答");
    fireEvent.click(screen.getByLabelText("附带画板二维图（含 SMILES）")); ask("第二轮"); await waitFor(() => expect(streamAssistantRequest).toHaveBeenCalledTimes(2));
    hide(); await act(async () => { finish(); }); show();
    expect(screen.queryByText("迟到消息")).toBeNull(); expect(screen.queryByText("应用候选结构")).toBeNull();
    cleanup(); setup(); expect(screen.getByText("第一轮")).toBeTruthy(); expect(screen.queryByText("第二轮")).toBeNull();
    act(() => retireSession()); expect(screen.queryByText("第一轮")).toBeNull();
  });
});
