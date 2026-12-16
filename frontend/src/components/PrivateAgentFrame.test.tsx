/* @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { PrivateAgentFrame } from "./PrivateAgentFrame";

const issue = vi.hoisted(() => vi.fn());
vi.mock("../auth/session", async importOriginal => ({ ...await importOriginal<object>(), privateFetch: issue }));
vi.mock("../auth/authMutationLock", () => ({ withAuthMutationLock: (work: () => Promise<unknown>) => work() }));
const origin = "https://agent.example.test";
const ticket = () => Response.json({ ticket: "ticket", handoff_id: "current", exchange_url: origin + "/_nexpoly/auth/exchange" });
afterEach(() => { cleanup(); vi.restoreAllMocks(); issue.mockReset(); localStorage.clear(); });

it("releases login preparation only for the verified frame, page and current challenge", async () => {
  issue.mockResolvedValue(ticket());
  const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
  const prepared = vi.fn();
  render(<PrivateAgentFrame url={origin} homeRequest={0} onLoginPreparation={prepared} />);
  const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
  const tell = (data: object, from = origin, source = frame.contentWindow) =>
    fireEvent(window, new MessageEvent("message", {origin:from, source, data}));
  await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
  tell({type:"nexpoly:openscience:ready", handoff_id:"current", page_context:"page"});
  const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
  fireEvent.load(frame);
  const challenge = post.mock.calls.at(-1)![0];
  tell({type:"nexpoly:openscience:verified",page_context:"page",nonce:challenge.nonce});
  expect(post.mock.calls.at(-1)![0].type).toBe("nexpoly:openscience:prepare-login");
  expect(prepared).not.toHaveBeenCalled();
  const ready = {type:"nexpoly:openscience:login-prepared",page_context:"page",nonce:challenge.nonce};
  tell({...ready,nonce:"different"});
  tell({...ready,page_context:"different"});
  tell(ready,"https://other.test");
  tell(ready,origin,window);
  // A new load requires its own successful recheck and preparation.
  fireEvent.load(frame);
  const latest = post.mock.calls.at(-1)![0];
  expect(latest.type).toBe("nexpoly:openscience:recheck");
  tell(ready);
  tell({type:"nexpoly:openscience:verified",page_context:"page",nonce:latest.nonce});
  tell(ready);
  expect(prepared).not.toHaveBeenCalled();
  tell({...ready,nonce:latest.nonce});
  tell({...ready,nonce:latest.nonce});
  expect(prepared).toHaveBeenCalledExactlyOnceWith(true);
});

it("navigates only after the expected window, source and handoff agree, and clears a revoked frame", async () => {
  issue.mockResolvedValue(ticket());
  const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(function (this: HTMLFormElement) {
    expect(this.action).toBe(origin + "/_nexpoly/auth/exchange");
    expect(new FormData(this).get("ticket")).toBe("ticket");
    expect(new FormData(this).get("browser_id")).toBeTruthy();
  });
  const unavailable = vi.fn();
  render(<PrivateAgentFrame url={origin + "/"} onUnavailable={unavailable} />);
  const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
  await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
  const message = (handoff_id: string, targetOrigin = origin, source = frame.contentWindow) =>
    fireEvent(window, new MessageEvent("message", { origin: targetOrigin, source,
      data: { type: "nexpoly:openscience:ready", handoff_id, page_context: "page" } }));
  message("previous");
  message("current", "https://another.test");
  message("current", origin, window);
  expect(frame.src).toBe("about:blank");
  message("current");
  expect(frame.src).toBe(origin + "/?np_page=page");
  fireEvent(window, new MessageEvent("message", {origin, source: frame.contentWindow,
    data: {type: "nexpoly:openscience:expired", page_context: "page"}}));
  expect(unavailable).toHaveBeenCalledOnce();
  expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
});

it("drops a ticket response arriving after the signed-in frame unmounts", async () => {
  let complete!: (response: Response) => void;
  issue.mockReturnValue(new Promise<Response>(resolve => { complete = resolve; }));
  const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
  const view = render(<PrivateAgentFrame url={origin} />);
  await waitFor(() => expect(issue).toHaveBeenCalledOnce());
  view.unmount();
  complete(ticket());
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(submit).not.toHaveBeenCalled();
});

it("keeps a queued cold handoff hidden past the ticket TTL and honors the startup deadline", async () => {
  vi.useFakeTimers();
  try {
    issue.mockResolvedValue(Response.json({ticket:"once", handoff_id:"queued",
      exchange_url:origin + "/_nexpoly/auth/exchange", startup_timeout_seconds:90}));
    const submit = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    render(<PrivateAgentFrame url={origin} />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(submit).toHaveBeenCalledOnce();
    await act(() => vi.advanceTimersByTimeAsync(65_000));
    expect((screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement).hidden).toBe(true);
    expect(screen.queryByRole("alert")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(35_001));
    expect(screen.getByText("工作区启动超时，请重试。")).toBeTruthy();
    expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("shows a retryable capacity refusal before opening a workspace", async () => {
  issue.mockResolvedValue(ticket());
  const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
  render(<PrivateAgentFrame url={origin} />);
  const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
  await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
  fireEvent(window, new MessageEvent("message", { origin, source: frame.contentWindow,
    data: { type: "nexpoly:openscience:error", handoff_id: "current", reason: "workspace_capacity" } }));
  expect(screen.getByText("工作区容量已满，请稍后重试。")).toBeTruthy();
  expect(screen.getByRole("button", { name: "重试" })).toBeTruthy();
  expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
});

it("preserves a cached tab and releases its own page on unload once", async () => {
  issue.mockResolvedValue(ticket());
  const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
  const beacon = vi.fn(() => true);
  vi.stubGlobal("navigator", Object.assign(Object.create(window.navigator), { sendBeacon: beacon }));
  try {
    const view = render(<PrivateAgentFrame url={origin} />);
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    fireEvent(window, new MessageEvent("message", { origin, source: frame.contentWindow,
      data: {type: "nexpoly:openscience:ready", handoff_id: "current", page_context: "tab-a"} }));
    fireEvent(window, new PageTransitionEvent("pagehide", {persisted: true}));
    expect(beacon).not.toHaveBeenCalled();
    fireEvent(window, new PageTransitionEvent("pagehide", {persisted: false}));
    view.unmount();
    expect(beacon).toHaveBeenCalledExactlyOnceWith(origin + "/_nexpoly/auth/leave",
      new URLSearchParams({page_context: "tab-a"}));
  } finally { vi.unstubAllGlobals(); }
});

it.each(["visibility", "bfcache"])("offers a retry if the same workspace is silent after %s restore", async restore => {
  vi.useFakeTimers();
  try {
    issue.mockResolvedValue(ticket());
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    render(<PrivateAgentFrame url={origin} homeRequest={0} />);
    await act(() => vi.advanceTimersByTimeAsync(0));
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const tell = (data: object) => fireEvent(window, new MessageEvent("message", {
      origin, source: frame.contentWindow, data: { page_context: "page", ...data },
    }));
    tell({ type: "nexpoly:openscience:ready", handoff_id: "current" });
    const post = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    fireEvent.load(frame);
    tell({ type: "nexpoly:openscience:verified", nonce: post.mock.calls.at(-1)![0].nonce });
    expect(frame.hidden).toBe(false);

    if (restore === "visibility") {
      const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
      fireEvent(document, new Event("visibilitychange"));
      hidden.mockReturnValue(false);
      fireEvent(document, new Event("visibilitychange"));
    } else {
      fireEvent(window, new PageTransitionEvent("pagehide", { persisted: true }));
      fireEvent(window, new PageTransitionEvent("pageshow", { persisted: true }));
    }
    expect(frame.hidden).toBe(true);
    await act(() => vi.advanceTimersByTimeAsync(60_001));
    expect(screen.getByRole("button", { name: "重试" })).toBeTruthy();
    expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("opens the scoped cleanup document on request and clears it on expiry", async () => {
  issue.mockResolvedValue(ticket());
  const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
  const verified = vi.fn();
  render(<PrivateAgentFrame url={origin} onVerified={verified} />);
  const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
  await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
  fireEvent(window, new MessageEvent("message", {origin, source:frame.contentWindow,
    data:{type:"nexpoly:openscience:cleanup", handoff_id:"current", page_context:"cold-page"}}));
  expect(frame.hidden).toBe(true);
  fireEvent.click(screen.getByRole("button", {name:"清理我的项目文件"}));
  expect(frame.src).toBe(origin + "/_nexpoly/cleanup?np_page=cold-page");
  fireEvent(window, new MessageEvent("message", {origin, source:frame.contentWindow,
    data:{type:"nexpoly:openscience:expired", page_context:"cold-page"}}));
  expect(screen.queryByTitle("我的项目文件")).toBeNull();
  expect(screen.queryByRole("button",{name:"清理我的项目文件"})).toBeNull();
  expect(verified).not.toHaveBeenCalled();
});

it("uses only the committed navigation's early check and invalidates it on concealment", async () => {
  for (const name of ["VITE_OPENSCIENCE_PER_USER", "VITE_OPENSCIENCE_REUSE_FRAME",
    "VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL", "VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL"]) vi.stubEnv(name, "true");
  try {
    issue.mockResolvedValue(ticket());
    const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    const entryRef: import("./PrivateAgentFrame").WorkspaceEntryRef = { current: null };
    const verified = vi.fn();
    const pane = (homeRequest: number) => <><button>助手</button><button>账号菜单</button><main aria-busy="true">
      <div data-module-content="home" data-module-phase="entering">
        <PrivateAgentFrame url={origin} homeRequest={homeRequest} entryRef={entryRef} onVerified={verified} />
      </div></main></>;
    const view = render(pane(0));
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const entryReceipt = vi.fn();
    frame.addEventListener("nexpoly:workspace-entry-authorized", entryReceipt);
    const tell = (data: Record<string, unknown>) => fireEvent(window, new MessageEvent("message", {
      origin, source: frame.contentWindow, data: { page_context: "page", ...data },
    }));
    expect(entryRef.current!()).toBeNull();
    tell({ type: "nexpoly:openscience:ready", handoff_id: "current" });
    const messages = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    const last = () => messages.mock.calls.at(-1)![0];
    const ack = (nonce: string, until = Date.now() + 15000) => tell({
      type: "nexpoly:openscience:verified", nonce, valid_until_ms: until, phased_entry_check: true,
    });
    fireEvent.load(frame);
    // An already-open older frame lacks the candidate protocol. It still enters on an ordinary recheck.
    tell({ type: "nexpoly:openscience:verified", nonce: last().nonce });
    expect(entryRef.current!()).toBeNull();
    expect(entryReceipt).not.toHaveBeenCalled();
    view.rerender(pane(1));
    expect(last().type).toBe("nexpoly:openscience:recheck");
    ack(last().nonce);
    const stale = entryRef.current!()!;
    const first = last();
    expect(first.type).toBe("nexpoly:openscience:prepare-entry");
    const trigger = screen.getByRole("button", {name:"助手"});
    trigger.focus();
    const live = entryRef.current!(trigger)!;
    const second = last();
    expect(second.nonce).not.toBe(first.nonce);
    stale.commit();
    stale.cancel();
    ack(second.nonce);
    expect(verified).toHaveBeenCalledTimes(2);
    live.commit();
    view.rerender(pane(2));
    expect(last()).toMatchObject({ type: "nexpoly:openscience:commit-entry", nonce: second.nonce, returnHome: true });
    expect(frame.hidden).toBe(true);
    ack(first.nonce);
    expect(frame.hidden).toBe(true);
    expect(entryReceipt).toHaveBeenCalledOnce();
    ack(second.nonce);
    expect(frame.hidden).toBe(false);
    expect(entryReceipt).toHaveBeenCalledTimes(2);
    expect(messages.mock.calls.some(([m])=>m.type==="nexpoly:openscience:focus-editor")).toBe(false);
    frame.closest("main")!.setAttribute("aria-busy","false");
    frame.closest("[data-module-content]")!.setAttribute("data-module-phase","idle");
    await waitFor(() => expect(last()).toMatchObject({type:"nexpoly:openscience:focus-editor", nonce:second.nonce}));
    expect(verified).toHaveBeenCalledTimes(3);
    const delayed = entryRef.current!()!;
    const delayedNonce = last().nonce;
    delayed.commit();
    view.rerender(pane(3));
    ack(delayedNonce, Date.now() - 1);
    expect(frame.hidden).toBe(true);
    expect(entryReceipt).toHaveBeenCalledTimes(2);
    expect(last().type).toBe("nexpoly:openscience:recheck");
    ack(last().nonce);
    const abandoned = entryRef.current!()!;
    const abandonedNonce = last().nonce;
    abandoned.cancel();
    expect(last()).toMatchObject({ type: "nexpoly:openscience:cancel-entry", nonce: abandonedNonce });
    abandoned.commit();
    view.rerender(pane(4));
    expect(last().type).toBe("nexpoly:openscience:recheck");
    ack(abandonedNonce);
    expect(frame.hidden).toBe(true);
    ack(last().nonce);
    const hiddenEntry = entryRef.current!()!;
    const hiddenNonce = last().nonce;
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    fireEvent(document, new Event("visibilitychange"));
    expect(last()).toMatchObject({ type: "nexpoly:openscience:cancel-entry", nonce: hiddenNonce });
    expect(entryRef.current!()).toBeNull();
    hiddenEntry.commit();
    view.rerender(pane(5));
    hidden.mockReturnValue(false);
    fireEvent(document, new Event("visibilitychange"));
    expect(last().type).toBe("nexpoly:openscience:recheck");
    ack(hiddenNonce);
    expect(frame.hidden).toBe(true);
    ack(last().nonce);
    expect(frame.hidden).toBe(false);
    const interruptions = [
      () => screen.getByRole("button", {name:"账号菜单"}).focus(),
      () => fireEvent(window, new Event("blur")),
    ];
    for (const [index, interrupt] of interruptions.entries()) {
      trigger.focus();
      frame.closest("main")!.setAttribute("aria-busy","true");
      const interruptedFocus = entryRef.current!(trigger)!;
      const focusNonce = last().nonce;
      interruptedFocus.commit();
      view.rerender(pane(6 + index));
      interrupt();
      ack(focusNonce);
      frame.closest("main")!.setAttribute("aria-busy","false");
      await act(async () => {});
      expect(messages.mock.calls.filter(([m])=>m.type==="nexpoly:openscience:focus-editor")).toHaveLength(1);
    }
    fireEvent.load(frame);
    const reloadNonce = last().nonce;
    expect(entryRef.current!()).toBeNull();
    tell({ type: "nexpoly:openscience:verified", nonce: reloadNonce });
    expect(entryRef.current!()).toBeNull();
  } finally {
    vi.unstubAllEnvs();
  }
});
