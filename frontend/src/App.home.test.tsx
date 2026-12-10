/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { StrictMode } from "react";
import App from "./App";
import { AuthProvider } from "./auth/AuthProvider";
import * as authLock from "./auth/authMutationLock";
import { GUEST_SESSION } from "./auth/session";
import { preloadPage } from "./pages";

// These cases exercise routing after transport; cold loading is covered separately.
beforeAll(async () => {
  await Promise.all(["researchTools", "structureWorkbench", "databaseFilter", "polytaoGeneration", "homopolymerPrediction", "monomerDft", "databaseQuery", "database", "knowledge", "monomerMdSimulation", "mdSimulationDemo", "monomerPolymerization", "highThroughputWorkflowDemo", "experimentWorkflowDemo", "reverseDesign", "conditionalGeneration", "explorer", "labData"].map(module => preloadPage(module as Parameters<typeof preloadPage>[0])));
});

vi.mock("./components/DatabaseFilterPage", () => ({
  DatabaseFilterPage: () => <div data-testid="database-filter-page">数据库筛选页面</div>
}));

const WORKSPACE_ORIGIN = "http://workspace.example.test:9011";
const WORKSPACE_URL = `${WORKSPACE_ORIGIN}/`;

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  window.localStorage.clear();
  vi.stubEnv("VITE_AGENT_WORKSPACE_URL", WORKSPACE_URL);
  vi.spyOn(window, "scrollTo").mockImplementation(() => {});
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

describe("智聚万物首页", () => {
  it("侧栏保留实验工具统一入口，并将总览和结构工作台独立置顶", () => {
    render(<App />);
    const navigation = screen.getByRole("navigation", { name: "业务模块" });
    const overview = screen.getByRole("button", { name: "系统总览" });
    const structureWorkbench = screen.getByRole("button", { name: "结构工作台" });
    const researchTools = screen.getByRole("button", { name: "实验工具" });
    expect(overview.closest("section")).toBeNull();
    expect(
      Array.from(navigation.querySelectorAll("[data-module-id]"))
        .slice(0, 3)
        .map(item => item.getAttribute("data-module-id"))
    ).toEqual(["overview", "structureWorkbench", "researchTools"]);
    const dataGroup = screen.getByRole("button", { name: "数据管理 Data" }) as HTMLButtonElement;
    const assistant = screen.getByRole("button", { name: "智能助手" });
    const buttons: HTMLElement[] = Array.from(navigation.querySelectorAll("button"));
    expect(structureWorkbench.closest("section")).toBeNull();
    expect(researchTools.closest("section")).toBeNull();
    expect(buttons.indexOf(overview)).toBeLessThan(buttons.indexOf(structureWorkbench));
    expect(buttons.indexOf(structureWorkbench)).toBeLessThan(buttons.indexOf(researchTools));
    expect(buttons.indexOf(researchTools)).toBeLessThan(buttons.indexOf(dataGroup));
    expect(buttons.indexOf(dataGroup)).toBeLessThan(buttons.indexOf(assistant));
    expect(screen.queryByRole("button", { name: "材料发现 Discover" })).toBeNull();
    expect(screen.queryByRole("button", { name: "材料设计 Build" })).toBeNull();
    expect(screen.queryByRole("button", { name: "实验优化 Optimize" })).toBeNull();
    expect(assistant.getAttribute("aria-current")).toBe("page");
    expect(dataGroup.disabled).toBe(true);
  });

  it("支持数据库筛选规范路由，并将旧地址历史替换到新路由", () => {
    window.history.replaceState({}, "", "/database-filter");
    const canonical = render(<App />);

    expect(screen.getByTestId("database-filter-page")).not.toBeNull();
    expect(screen.getByRole("button", { name: "实验工具" }).getAttribute("aria-current")).toBe("page");

    window.history.pushState({}, "", "/database");
    fireEvent(window, new PopStateEvent("popstate"));
    expect(screen.queryByTestId("database-filter-page")).toBeNull();
    window.history.pushState({}, "", "/database-filter");
    fireEvent(window, new PopStateEvent("popstate"));
    expect(screen.getByTestId("database-filter-page")).not.toBeNull();
    canonical.unmount();

    window.history.replaceState({}, "", "/database/property-filter");
    render(<App />);
    expect(window.location.pathname).toBe("/database-filter");
    expect(screen.getByTestId("database-filter-page")).not.toBeNull();
  });

  it("将旧知识检索重复 term 深链规范化为 AND 分组", async () => {
    window.history.replaceState({}, "", "/knowledge?q=epoxy+OR+NMP&term=epoxy&term=NMP");
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({
      query: "epoxy；NMP",
      groups: [{ terms: ["epoxy"] }, { terms: ["NMP"] }],
      terms: ["epoxy", "NMP"],
      page: 1,
      page_size: 20,
      query_time_ms: 1,
      total: 0,
      results: []
    }), { status: 200, headers: { "Content-Type": "application/json" } }));

    render(<App />);

    expect((screen.getByRole("searchbox", { name: "本地知识库检索词" }) as HTMLInputElement).value).toBe("epoxy；NMP");
    await waitFor(() => expect(new URLSearchParams(window.location.search).get("q")).toBe("epoxy；NMP"));
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const request = fetchMock.mock.calls.find(([url]) => String(url).includes("/knowledge/search"));
    expect(request).toBeDefined();
    expect(JSON.parse(String(request?.[1]?.body))).toEqual(expect.objectContaining({
      query: "epoxy；NMP",
      groups: [{ terms: ["epoxy"] }, { terms: ["NMP"] }]
    }));
  });

  it("未配置工作台时只显示同步占位且不挂载 iframe", () => {
    // unstubAllEnvs restores the process value, which may be configured in dev.
    vi.stubEnv("VITE_AGENT_WORKSPACE_URL", undefined);
    render(<App />);

    expect(screen.queryByText("今天研究什么聚合物问题？")).toBeNull();
    expect(screen.getByText("正在同步", { selector: '[role="status"]' })).not.toBeNull();
    expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "展开项目" }));
    expect((screen.getByRole("button", { name: "搜索项目" }) as HTMLButtonElement).disabled).toBe(
      true
    );
    expect((screen.getByRole("button", { name: "新建项目" }) as HTMLButtonElement).disabled).toBe(
      true
    );
    expect(screen.getByText("正在同步项目…")).not.toBeNull();
    expect(screen.getByText("正在同步会话…")).not.toBeNull();
  });

  it.each(["   ", "file:///tmp/workspace", "https://user:secret@workspace.example.test"])(
    "工作台配置 %s 无效时保持同步占位",
    (workspaceUrl) => {
      vi.stubEnv("VITE_AGENT_WORKSPACE_URL", workspaceUrl);
      render(<App />);

      expect(screen.getByText("正在同步", { selector: '[role="status"]' })).not.toBeNull();
      expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
    }
  );

  it("使用部署环境配置的 9011 智能体工作台地址", () => {
    render(<App />);

    expect(screen.getByTitle("智聚万物智能体工作台").getAttribute("src")).toBe(WORKSPACE_URL);
  });

  function renderPrivateResearchTools(reuseFrame?: string, strict = false) {
    const origin = "https://agent.example.test";
    window.history.replaceState({}, "", "/research-tools");
    vi.stubEnv("VITE_OPENSCIENCE_PER_USER", "true");
    vi.stubEnv("VITE_OPENSCIENCE_REUSE_FRAME", reuseFrame);
    vi.stubEnv("VITE_OPENSCIENCE_ROUTER_URL", origin);
    vi.spyOn(authLock, "withAuthMutationLock").mockImplementation(async work => work());
    const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    let account = "member";
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async url => {
      if (String(url).endsWith("/workspace-ticket"))
        return Response.json({ticket:"ticket", handoff_id:"handoff", exchange_url:origin + "/_nexpoly/auth/exchange"});
      return Response.json({authenticated:true, user:{id:account, username:account, must_change_password:false},
        session_id:`login-${account}`, csrf_token:"csrf", account_type:"member", capabilities:{"openscience.use":true}});
    });
    const app = <AuthProvider><App /></AuthProvider>;
    render(strict ? <StrictMode>{app}</StrictMode> : app);
    return {origin, fetch, submitted, switchAccount(next: string) { account = next; fireEvent(window, new Event("focus")); }};
  }

  it.each([undefined, "false"])("隔离候选在复用配置为 %s 时仍预加载并在点击时重新挂载", async reuseFrame => {
    const {submitted} = renderPrivateResearchTools(reuseFrame);
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const initial = screen.getByTitle("智聚万物智能体工作台");
    fireEvent.click(screen.getByRole("button", {name:"智能助手"}));
    await waitFor(() => expect(submitted).toHaveBeenCalledTimes(2));
    expect(screen.getByTitle(initial.title)).not.toBe(initial);
  });

  it.each(["commit", "redirect", "switchAccount"])("十户签票与离场动画重叠，提交前的处理为 %s", async action => {
    const {fetch, submitted, switchAccount} = renderPrivateResearchTools("true", true);
    // The asynchronous session check mounts App under StrictMode. Let its
    // initial effect cleanup and replay finish before starting a real exit.
    await act(async () => {});
    const assistant = screen.getByRole("button", {name:"智能助手"});
    const content = document.querySelector<HTMLElement>('[data-module-content="researchTools"]')!;
    const animation = {cancel: vi.fn(), onfinish: null as (() => void) | null};
    content.animate = vi.fn(() => animation as unknown as Animation);
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    const tickets = () => fetch.mock.calls.filter(([url]) => String(url).endsWith("/workspace-ticket"));
    expect(tickets()).toHaveLength(0);
    fireEvent.click(assistant);
    await waitFor(() => expect(tickets()).toHaveLength(1));
    expect(window.location.pathname).toBe("/research-tools");
    expect(content.dataset.modulePhase).toBe("exiting");
    expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
    expect(submitted).not.toHaveBeenCalled();
    if (action === "switchAccount") {
      switchAccount("second");
      await waitFor(() => expect(content.isConnected).toBe(false));
      expect(window.location.pathname).toBe("/research-tools");
      expect(submitted).not.toHaveBeenCalled();
      return;
    }
    if (action === "redirect") {
      window.history.pushState({}, "", "/help/usage");
      fireEvent(window, new PopStateEvent("popstate"));
    } else {
      fireEvent.click(assistant);
    }
    act(() => animation.onfinish?.());
    if (action === "redirect") {
      expect(window.location.pathname).toBe("/help/usage");
      expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
      expect(submitted).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
      expect(window.location.pathname).toBe("/");
    }
    expect(tickets()).toHaveLength(1);
  });

  it("隔离模式首次点击才申请工作区，返回时保留页面并等待本次授权复核", async () => {
    const {origin, fetch, submitted} = renderPrivateResearchTools("true");
    const assistant = await screen.findByRole("button", {name:"智能助手"});
    expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
    expect(fetch.mock.calls.some(([url]) => String(url).endsWith("/workspace-ticket"))).toBe(false);
    fireEvent.click(assistant);
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const send = (data: Record<string, unknown>) => fireEvent(window, new MessageEvent("message", {source:frame.contentWindow, origin, data}));
    // Another click during the exchange still waits for the same startup.
    fireEvent.click(assistant);
    expect(screen.getByTitle(frame.title)).toBe(frame);
    send({type:"nexpoly:openscience:ready", page_context:"page", handoff_id:"handoff"});
    const messages = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    const lastCheck = () => messages.mock.calls.filter(([data]) => data.type === "nexpoly:openscience:recheck").at(-1)![0];
    const confirm = (nonce: string) => send({type:"nexpoly:openscience:verified", page_context:"page", nonce});
    fireEvent.load(frame);
    const firstNonce = lastCheck().nonce;
    confirm(firstNonce);
    expect(frame.hidden).toBe(false);
    fireEvent.click(screen.getByRole("button", {name:"实验工具"}));
    fireEvent.click(assistant);
    expect(screen.getByTitle(frame.title)).toBe(frame);
    expect(frame.hidden).toBe(true);
    expect(lastCheck().returnHome).toBe(true);
    confirm(firstNonce);
    expect(frame.hidden).toBe(true);
    confirm(lastCheck().nonce);
    expect(frame.hidden).toBe(false);
    expect(submitted).toHaveBeenCalledOnce();
  });

  it.each([false, true])("登录预热后逐次复核，提前复核开关 %s", async early => {
    vi.stubEnv("VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL", String(early));
    vi.stubEnv("VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL", "true");
    const {origin, fetch, submitted} = renderPrivateResearchTools("true", true);
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const send = (data: Record<string, unknown>) => fireEvent(window, new MessageEvent("message", {source:frame.contentWindow,origin,data}));
    send({type:"nexpoly:openscience:ready", page_context:"page", handoff_id:"handoff"});
    const messages = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    const check = () => messages.mock.calls.filter(([data]) => ["nexpoly:openscience:recheck", "nexpoly:openscience:commit-entry"].includes(data.type)).at(-1)![0];
    fireEvent.load(frame);
    const initial = check();
    expect(initial.freshAuthorization).toBe(true);
    send({type:"nexpoly:openscience:verified",page_context:"page",nonce:initial.nonce,phased_entry_check:early});
    send({namespace:"openscience.zhijupoly",version:1,type:"general.sessions.snapshot",
      sessions:[{id:"ses_test",title:"登录预备中的私有历史",updatedAt:1}]});
    expect(screen.queryByText("登录预备中的私有历史")).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:"智能助手"}));
    await waitFor(() => expect(check().nonce).not.toBe(initial.nonce));
    expect(check().freshAuthorization).toBe(true);
    const prepared = messages.mock.calls.filter(([data]) => data.type === "nexpoly:openscience:prepare-entry");
    expect(prepared).toHaveLength(early ? 1 : 0);
    if (early) expect(check()).toMatchObject({type: "nexpoly:openscience:commit-entry", nonce: prepared[0][0].nonce});
    expect(frame.hidden).toBe(true);
    send({type:"nexpoly:openscience:verified",page_context:"page",nonce:initial.nonce,phased_entry_check:early});
    expect(frame.hidden).toBe(true);
    send({type:"nexpoly:openscience:verified",page_context:"page",nonce:check().nonce,valid_until_ms:Date.now()+15000,phased_entry_check:early});
    expect(screen.getByTitle(frame.title)).toBe(frame);
    expect(frame.hidden).toBe(false);
    const buttonEntry = check().nonce;
    fireEvent.click(screen.getByRole("button", {name:"实验工具"}));
    await waitFor(() => expect(window.location.pathname).toBe("/research-tools"));
    window.history.pushState({}, "", "/");
    fireEvent.popState(window);
    await waitFor(() => expect(check().nonce).not.toBe(buttonEntry));
    expect(check().type).toBe("nexpoly:openscience:recheck");
    expect(frame.hidden).toBe(true);
    send({type:"nexpoly:openscience:verified",page_context:"page",nonce:buttonEntry});
    expect(frame.hidden).toBe(true);
    send({type:"nexpoly:openscience:verified",page_context:"page",nonce:check().nonce,valid_until_ms:Date.now()+15000,phased_entry_check:early});
    expect(frame.hidden).toBe(false);
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/workspace-ticket"))).toHaveLength(1);
  });

  it("切号后丢弃保留的旧页面与迟到快照，新账号在点击时获取自己的工作区", async () => {
    const {origin, submitted, switchAccount} = renderPrivateResearchTools("true");
    fireEvent.click(await screen.findByRole("button", {name:"智能助手"}));
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const first = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const post = (source: Window, data: Record<string, unknown>) =>
      fireEvent(window, new MessageEvent("message", {source, origin, data}));
    post(first.contentWindow!, {type:"nexpoly:openscience:ready", handoff_id:"handoff", page_context:"a"});
    const firstWindow = first.contentWindow!;
    const messages = vi.spyOn(firstWindow, "postMessage").mockImplementation(() => {});
    fireEvent.load(first);
    const check = messages.mock.calls.find(([data]) => data.type === "nexpoly:openscience:recheck")![0];
    const ack = {type:"nexpoly:openscience:verified", page_context:"a", nonce:check.nonce};
    const snapshot = {namespace:"openscience.zhijupoly", version:1, type:"general.sessions.snapshot", activeSessionID:null,
      sessions:[{id:"a", title:"第一户的私人记录", updatedAt:1}]};
    post(firstWindow, ack); post(firstWindow, snapshot);
    expect(screen.getByText("第一户的私人记录")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", {name:"实验工具"}));
    switchAccount("second");
    await screen.findByRole("button", {name:"账号菜单：second"});
    expect(screen.queryByTitle(first.title)).toBeNull();
    expect(screen.queryByText("第一户的私人记录")).toBeNull();
    expect(submitted).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", {name:"智能助手"}));
    await waitFor(() => expect(submitted).toHaveBeenCalledTimes(2));
    const second = screen.getByTitle(first.title) as HTMLIFrameElement;
    post(firstWindow, ack); post(firstWindow, snapshot);
    expect(second.hidden).toBe(true);
    expect(screen.queryByText("第一户的私人记录")).toBeNull();
    post(second.contentWindow!, {type:"nexpoly:openscience:ready", handoff_id:"handoff", page_context:"b"});
    post(second.contentWindow!, {type:"nexpoly:openscience:expired", page_context:"b"});
    expect(screen.queryByTitle(first.title)).toBeNull();
    expect(screen.getByRole("alert").textContent).toContain("授权已失效");
  });

  it.each([undefined, "http://agent.example.test/", "https://workspace.example.test:9011/"])(
    "个人模式拒绝无效独立来源 %s，即使已配置共享地址",
    (value) => {
      vi.stubEnv("VITE_OPENSCIENCE_PER_USER", "true");
      vi.stubEnv("VITE_OPENSCIENCE_ROUTER_URL", value);
      const fetch = vi.spyOn(globalThis, "fetch");
      render(<App />);
      expect(screen.getByRole("alert").textContent).toContain("个人工作区地址未配置或无效");
      expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull();
      expect(fetch).not.toHaveBeenCalled();
    }
  );

  it.each([undefined, "true"])("复用配置 %s 下撤权清除侧栏和页面，恢复权限须重新验证", async reuseFrame => {
    vi.stubEnv("VITE_OPENSCIENCE_PER_USER", "true");
    vi.stubEnv("VITE_OPENSCIENCE_REUSE_FRAME", reuseFrame);
    const origin = "https://agent.example.test";
    vi.stubEnv("VITE_OPENSCIENCE_ROUTER_URL", origin);
    let allowed = true;
    vi.spyOn(authLock, "withAuthMutationLock").mockImplementation(async work => work());
    const submitted = vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {});
    vi.spyOn(globalThis, "fetch").mockImplementation(async url => {
      if (String(url).endsWith("/workspace-ticket")) {
        return Response.json({ticket: "ticket", handoff_id: "handoff", exchange_url: origin + "/_nexpoly/auth/exchange"});
      }
      return Response.json({authenticated: true, user: {id: "member", username: "member", must_change_password: false},
        session_id: "same-login", csrf_token: "csrf", account_type: "member", capabilities: {"openscience.use": allowed}});
    });
    render(<AuthProvider><App /></AuthProvider>);
    await waitFor(() => expect(submitted).toHaveBeenCalledOnce());
    const frame = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const send = (data: Record<string, unknown>) => fireEvent(window, new MessageEvent("message", {
      source: frame.contentWindow, origin, data,
    }));
    send({type: "nexpoly:openscience:ready", handoff_id: "handoff", page_context: "page"});
    const messages = vi.spyOn(frame.contentWindow!, "postMessage").mockImplementation(() => {});
    const nonce = () => messages.mock.calls.filter(([message]) => message.type === "nexpoly:openscience:recheck").at(-1)![0].nonce;
    const verified = (value: string) => send({type: "nexpoly:openscience:verified", page_context: "page", nonce: value});
    const snapshots = () => {
      send({namespace: "openscience.zhijupoly", version: 1, type: "projects.snapshot", activeDirectory: null,
        projects: [{directory: "/owned", name: "私有项目", displayPath: "/owned", updatedAt: 1, favorite: false}]});
      send({namespace: "openscience.zhijupoly", version: 1, type: "general.sessions.snapshot", activeSessionID: null,
        sessions: [{id: "owned", title: "私有会话", updatedAt: 1}]});
    };
    fireEvent.load(frame);
    const oldNonce = nonce();
    verified(oldNonce);
    snapshots();
    fireEvent.click(screen.getByRole("button", {name: "展开项目"}));
    expect(screen.getByText("私有项目")).toBeTruthy();
    expect(screen.getByText("私有会话")).toBeTruthy();
    const hidden = vi.spyOn(document, "hidden", "get").mockReturnValue(true);
    fireEvent(document, new Event("visibilitychange"));
    expect(screen.queryByText("私有会话")).toBeNull();
    if (reuseFrame) expect(frame.hidden).toBe(true);
    hidden.mockReturnValue(false);
    fireEvent(document, new Event("visibilitychange"));
    verified(oldNonce);
    snapshots();
    if (reuseFrame) expect(frame.hidden).toBe(true);
    expect(screen.queryByText("私有项目")).toBeNull();
    expect(screen.queryByText("私有会话")).toBeNull();
    verified(nonce());
    snapshots();
    expect(frame.hidden).toBe(false);
    expect(screen.getByText("私有项目")).toBeTruthy();
    expect(screen.getByText("私有会话")).toBeTruthy();
    expect(submitted).toHaveBeenCalledOnce();
    allowed = false;
    fireEvent(window, new Event("focus"));
    await waitFor(() => expect(screen.queryByTitle("智聚万物智能体工作台")).toBeNull());
    expect(screen.queryByText("私有项目")).toBeNull();
    expect(screen.queryByText("私有会话")).toBeNull();
    allowed = true;
    fireEvent(window, new Event("focus"));
    await screen.findByTitle("智聚万物智能体工作台");
    expect(screen.queryByText("私有项目")).toBeNull();
    expect(screen.queryByText("私有会话")).toBeNull();
  });

  it("使用部署环境配置的智能体工作台地址", () => {
    vi.stubEnv("VITE_AGENT_WORKSPACE_URL", "https://workspace.example.test");

    render(<App />);

    expect(screen.getByTitle("智聚万物智能体工作台").getAttribute("src")).toBe(
      "https://workspace.example.test/"
    );
  });

  it("接收工作台项目快照并从侧栏发送打开命令", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();
    const postMessage = vi.spyOn(frameWindow!, "postMessage").mockImplementation(() => {});

    fireEvent.load(workspace);
    expect(postMessage).toHaveBeenCalledWith(
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "projects.request"
      },
      WORKSPACE_ORIGIN
    );
    expect(postMessage).toHaveBeenCalledWith(
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "general.sessions.request"
      },
      WORKSPACE_ORIGIN
    );

    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "projects.snapshot",
          projects: [
            {
              directory: "/home/codexlab/DevTool/Alpha",
              name: "Alpha",
              displayPath: "~/DevTool/Alpha",
              updatedAt: 200,
              favorite: true
            }
          ],
          activeDirectory: null
        }
      })
    );

    fireEvent.click(await waitFor(() => screen.getByRole("button", { name: "展开项目" })));
    const projectButton = await waitFor(() => {
      const button = screen
        .getAllByRole("button")
        .find(
          (candidate) =>
            candidate.getAttribute("data-project-directory") === "/home/codexlab/DevTool/Alpha"
        );
      if (!button) {
        throw new Error("尚未渲染 Alpha 项目按钮");
      }
      return button;
    });
    fireEvent.click(projectButton);

    expect(postMessage).toHaveBeenCalledWith(
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "project.open",
        directory: "/home/codexlab/DevTool/Alpha"
      },
      WORKSPACE_ORIGIN
    );
  });

  it("从侧栏发送搜索项目和新建项目命令", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();
    const postMessage = vi.spyOn(frameWindow!, "postMessage").mockImplementation(() => {});

    fireEvent.load(workspace);
    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "projects.snapshot",
          projects: [],
          activeDirectory: null
        }
      })
    );

    fireEvent.click(screen.getByRole("button", { name: "展开项目" }));
    const browseButton = await waitFor(() => screen.getByRole("button", { name: "搜索项目" }));
    expect((browseButton as HTMLButtonElement).disabled).toBe(false);
    postMessage.mockClear();

    fireEvent.click(browseButton);
    fireEvent.click(screen.getByRole("button", { name: "新建项目" }));

    expect(postMessage).toHaveBeenNthCalledWith(
      1,
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "projects.browse"
      },
      WORKSPACE_ORIGIN
    );
    expect(postMessage).toHaveBeenNthCalledWith(
      2,
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "project.new"
      },
      WORKSPACE_ORIGIN
    );
  });

  it("从项目菜单发送收藏目标状态和归档命令", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();
    const postMessage = vi.spyOn(frameWindow!, "postMessage").mockImplementation(() => {});

    fireEvent.load(workspace);
    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "projects.snapshot",
          projects: [
            {
              directory: "/home/codexlab/DevTool/Alpha",
              name: "Alpha",
              displayPath: "~/DevTool/Alpha",
              updatedAt: 200,
              favorite: true
            }
          ],
          activeDirectory: "/home/codexlab/DevTool/Alpha"
        }
      })
    );

    const menuButton = await waitFor(() => screen.getByRole("button", { name: "打开 Alpha 项目菜单" }));
    postMessage.mockClear();

    fireEvent.click(menuButton);
    fireEvent.click(screen.getByRole("menuitem", { name: "取消收藏" }));
    fireEvent.click(menuButton);
    fireEvent.click(screen.getByRole("menuitem", { name: "归档项目" }));

    expect(postMessage).toHaveBeenNthCalledWith(
      1,
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "project.favorite.set",
        directory: "/home/codexlab/DevTool/Alpha",
        favorite: false
      },
      WORKSPACE_ORIGIN
    );
    expect(postMessage).toHaveBeenNthCalledWith(
      2,
      {
        namespace: "openscience.zhijupoly",
        version: 1,
        type: "project.archive",
        directory: "/home/codexlab/DevTool/Alpha"
      },
      WORKSPACE_ORIGIN
    );
  });

  it("接收通用会话快照并发送新建、打开、重命名和删除命令", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();
    const postMessage = vi.spyOn(frameWindow!, "postMessage").mockImplementation(() => {});

    fireEvent.load(workspace);
    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.sessions.snapshot",
          sessions: [
            { id: "ses_new", title: "新的研究对话", updatedAt: 200 },
            { id: "ses_old", title: "旧的实验记录", updatedAt: 100 }
          ],
          activeSessionID: "ses_new"
        }
      })
    );

    await waitFor(() => screen.getByRole("button", { name: "新的研究对话" }));
    postMessage.mockClear();

    fireEvent.click(screen.getByRole("button", { name: "新建对话" }));
    fireEvent.click(screen.getByRole("button", { name: "旧的实验记录" }));
    fireEvent.doubleClick(screen.getByRole("button", { name: "新的研究对话" }));
    const renameInput = screen.getByRole("textbox", { name: "重命名会话" });
    fireEvent.change(renameInput, { target: { value: "更新后的标题" } });
    fireEvent.keyDown(renameInput, { key: "Enter" });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    fireEvent.click(screen.getByRole("button", { name: "删除会话 旧的实验记录" }));

    expect(postMessage.mock.calls).toEqual([
      [
        {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.session.new"
        },
        WORKSPACE_ORIGIN
      ],
      [
        {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.session.open",
          sessionID: "ses_old"
        },
        WORKSPACE_ORIGIN
      ],
      [
        {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.session.rename",
          sessionID: "ses_new",
          title: "更新后的标题"
        },
        WORKSPACE_ORIGIN
      ],
      [
        {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.session.delete",
          sessionID: "ses_old"
        },
        WORKSPACE_ORIGIN
      ]
    ]);
  });

  it("打开项目保留历史对话，返回根通用页面后重新同步会话", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();
    const postMessage = vi.spyOn(frameWindow!, "postMessage").mockImplementation(() => {});
    const sessions = [
      { id: "ses_new", title: "新的研究对话", updatedAt: 200 },
      { id: "ses_old", title: "旧的实验记录", updatedAt: 100 }
    ];
    function publishSessions(source: Window | null, activeSessionID: string) {
      window.dispatchEvent(new MessageEvent("message", {
        source,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "general.sessions.snapshot",
          sessions,
          activeSessionID
        }
      }));
    }

    expect((screen.getByRole("button", { name: "新建对话" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole("searchbox", { name: "搜索会话" })).not.toBeNull();
    expect(screen.getByText("正在同步会话…")).not.toBeNull();

    fireEvent.load(workspace);
    publishSessions(frameWindow, "ses_new");
    await waitFor(() => {
      expect((screen.getByRole("button", { name: "新建对话" }) as HTMLButtonElement).disabled).toBe(false);
      expect(screen.getByRole("button", { name: "新的研究对话" }).getAttribute("aria-current")).toBe("page");
    });
    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "projects.snapshot",
          projects: [
            {
              directory: "/home/codexlab/DevTool/Alpha",
              name: "Alpha",
              displayPath: "~/DevTool/Alpha",
              updatedAt: 200,
              favorite: false
            }
          ],
          activeDirectory: null
        }
      })
    );

    fireEvent.click(await waitFor(() => screen.getByRole("button", { name: "展开项目" })));
    const projectButton = await waitFor(() => {
      const button = screen
        .getAllByRole("button")
        .find((candidate) => candidate.getAttribute("data-project-directory") === "/home/codexlab/DevTool/Alpha");
      if (!button) {
        throw new Error("尚未渲染 Alpha 项目按钮");
      }
      return button;
    });
    fireEvent.click(projectButton);

    expect(postMessage).toHaveBeenCalledWith({
      namespace: "openscience.zhijupoly",
      version: 1,
      type: "project.open",
      directory: "/home/codexlab/DevTool/Alpha"
    }, WORKSPACE_ORIGIN);
    expect((screen.getByRole("button", { name: "新建对话" }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.getByRole("button", { name: "新的研究对话" }).getAttribute("aria-current")).toBeNull();
    expect(screen.getByRole("button", { name: "旧的实验记录" })).not.toBeNull();
    expect(screen.getByRole("button", { name: "对话" }).getAttribute("aria-current")).toBeNull();
    const search = screen.getByRole("searchbox", { name: "搜索会话" });
    fireEvent.change(search, { target: { value: "实验" } });
    expect(screen.queryByRole("button", { name: "新的研究对话" })).toBeNull();
    expect(screen.getByRole("button", { name: "旧的实验记录" })).not.toBeNull();
    fireEvent.change(search, { target: { value: "" } });

    fireEvent.click(screen.getByRole("button", { name: "对话" }));
    const rootWorkspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    expect(rootWorkspace).not.toBe(workspace);
    expect(rootWorkspace.src).toBe(WORKSPACE_URL);
    expect(screen.getByRole("button", { name: "对话" }).getAttribute("aria-current")).toBe("page");
    expect((screen.getByRole("button", { name: "新建对话" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole("searchbox", { name: "搜索会话" })).not.toBeNull();
    expect(screen.getByText("正在同步会话…")).not.toBeNull();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "展开项目" }).getAttribute("aria-expanded")).toBe("false");
    });
    expect(screen.queryByRole("button", { name: "搜索项目" })).toBeNull();
    expect(
      screen
        .queryAllByRole("button")
      .find((candidate) => candidate.getAttribute("data-project-directory") === "/home/codexlab/DevTool/Alpha")
    ).toBeUndefined();

    const rootFrameWindow = rootWorkspace.contentWindow;
    expect(rootFrameWindow).not.toBeNull();
    const rootPostMessage = vi.spyOn(rootFrameWindow!, "postMessage").mockImplementation(() => {});
    fireEvent.load(rootWorkspace);
    expect(rootPostMessage).toHaveBeenCalledWith({
      namespace: "openscience.zhijupoly",
      version: 1,
      type: "general.sessions.request"
    }, WORKSPACE_ORIGIN);
    publishSessions(rootFrameWindow, "ses_old");
    await waitFor(() => {
      expect((screen.getByRole("button", { name: "新建对话" }) as HTMLButtonElement).disabled).toBe(false);
      expect(screen.getByRole("button", { name: "旧的实验记录" }).getAttribute("aria-current")).toBe("page");
      expect(screen.getByRole("button", { name: "新的研究对话" }).getAttribute("aria-current")).toBeNull();
    });
  });

  it("离开首页后清除工作台活动态，并由智能助手入口返回原工作台地址", () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台");
    const assistant = screen.getByRole("button", { name: "智能助手" });
    const conversationEntry = screen.getByRole("button", { name: "对话" });
    expect(assistant.getAttribute("aria-current")).toBe("page");
    expect(conversationEntry.getAttribute("aria-current")).toBe("page");

    fireEvent.click(screen.getByRole("button", { name: "实验工具" }));

    expect(assistant.getAttribute("aria-current")).toBeNull();
    expect(conversationEntry.getAttribute("aria-current")).toBeNull();
    fireEvent.click(assistant);
    expect(window.location.pathname).toBe("/");
    expect(assistant.getAttribute("aria-current")).toBe("page");
    expect(conversationEntry.getAttribute("aria-current")).toBe("page");
    const reopenedWorkspace = screen.getByTitle("智聚万物智能体工作台");
    expect(reopenedWorkspace).not.toBe(workspace);
    expect(reopenedWorkspace.getAttribute("src")).toBe(WORKSPACE_URL);
  });

  it("离开首页后不再把 OpenScience 项目标记为当前页面", async () => {
    render(<App />);

    const workspace = screen.getByTitle("智聚万物智能体工作台") as HTMLIFrameElement;
    const frameWindow = workspace.contentWindow;
    expect(frameWindow).not.toBeNull();

    window.dispatchEvent(
      new MessageEvent("message", {
        source: frameWindow,
        origin: WORKSPACE_ORIGIN,
        data: {
          namespace: "openscience.zhijupoly",
          version: 1,
          type: "projects.snapshot",
          projects: [
            {
              directory: "/home/codexlab/DevTool/Alpha",
              name: "Alpha",
              displayPath: "~/DevTool/Alpha",
              updatedAt: 200,
              favorite: true
            }
          ],
          activeDirectory: "/home/codexlab/DevTool/Alpha"
        }
      })
    );

    await waitFor(() => {
      const activeProject = screen
        .getAllByRole("button")
        .find(
          (candidate) =>
            candidate.getAttribute("data-project-directory") === "/home/codexlab/DevTool/Alpha"
        );
      expect(activeProject?.getAttribute("aria-current")).toBe("page");
    });

    fireEvent.click(screen.getByRole("button", { name: "实验工具" }));
    fireEvent.click(screen.getByRole("button", { name: "展开项目" }));

    const inactiveProject = screen
      .getAllByRole("button")
      .find(
        (candidate) =>
          candidate.getAttribute("data-project-directory") === "/home/codexlab/DevTool/Alpha"
      );
    expect(inactiveProject?.getAttribute("aria-current")).toBeNull();
  });
});


describe("游客共享工作空间", () => {
  it("隐藏订阅时阻断直接地址、历史导航与订阅事件，并保留登录入口", async () => {
    vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false"); vi.stubEnv("VITE_REGISTRATION_ENABLED", "false");
    window.history.replaceState({}, "", "/account/subscription/?old=order#private");
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => Promise.resolve(new Response(JSON.stringify(GUEST_SESSION), { headers: { "Content-Type": "application/json" } })));
    render(<AuthProvider><App /></AuthProvider>);
    await screen.findByRole("button", { name: "游客账号菜单" });
    expect(window.location.pathname + window.location.search + window.location.hash).toBe("/");
    fireEvent(window, new Event("nexpoly:open-subscription"));
    expect(window.location.pathname).toBe("/");
    expect(screen.getByRole("heading", { name: "对话", level: 1 })).toBeTruthy();
    window.history.pushState({}, "", "/account/subscription?old=order");
    fireEvent(window, new PopStateEvent("popstate"));
    await waitFor(() => expect(window.location.pathname + window.location.search).toBe("/"));
    expect(screen.getByRole("heading", { name: "对话", level: 1 })).toBeTruthy();
    expect(screen.queryByText("会员订阅")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "游客账号菜单" }));
    expect(screen.getByRole("menuitem", { name: "登录" })).toBeTruthy();
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual(["/api/v1/auth/session"]);
  });

  it("隐藏订阅后普通账号只显示权限说明并保留个人用量", async () => {
    vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
    const ordinary = { ...GUEST_SESSION, authenticated: true, account_type: "free", user: { id: "ordinary", username: "ordinary", must_change_password: false }, session_id: "ordinary-session", csrf_token: "ordinary-csrf" };
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => Promise.resolve(new Response(JSON.stringify(ordinary), { headers: { "Content-Type": "application/json" } })));
    render(<AuthProvider><App /></AuthProvider>);
    await screen.findByRole("button", { name: "账号菜单：ordinary" });
    expect(screen.queryByText(/开通会员/)).toBeNull();
    expect(screen.getByText("当前账号暂无发送消息权限")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "账号菜单：ordinary" }));
    expect(screen.queryByRole("menuitem", { name: "会员订阅" })).toBeNull();
    expect(screen.getByRole("menuitem", { name: "我的用量" })).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: "修改密码" })).toBeTruthy();
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual(["/api/v1/auth/session"]);
  });

  it("普通账号使用游客业务界面并保留会员订阅入口", async () => {
    const ordinary = { ...GUEST_SESSION, authenticated: true, account_type: "free", user: { id: "ordinary", username: "ordinary", must_change_password: false }, session_id: "ordinary-session", csrf_token: "ordinary-csrf" };
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(ordinary), { headers: { "Content-Type": "application/json" } }));
    render(<AuthProvider><App /></AuthProvider>);
    await screen.findByRole("button", { name: "账号菜单：ordinary" });
    expect(screen.getByRole("heading", { name: "对话", level: 1 })).toBeTruthy();
    expect(screen.getByText("开通会员后即可发送消息")).toBeTruthy();
    expect(document.querySelector("iframe")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "账号菜单：ordinary" }));
    expect(screen.getByRole("menuitem", { name: "会员订阅" })).toBeTruthy();
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual(["/api/v1/auth/session"]);
  });
  function guestPage() {
    const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify(GUEST_SESSION), { headers: { "Content-Type": "application/json" } }));
    render(<AuthProvider><App /></AuthProvider>);
    return fetch;
  }

  it("使用普通模块导航和对话布局，且不连接 OpenScience 或后台服务", async () => {
    const fetch = guestPage();
    await screen.findByRole("button", { name: "游客账号菜单" });
    expect(screen.getByRole("navigation", { name: "业务模块" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "对话", level: 1 })).toBeTruthy();
    expect(screen.getByRole("tab", { name: "聊天" })).toBeTruthy();
    expect(document.querySelector("iframe")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent(window, new MessageEvent("message", { origin: WORKSPACE_ORIGIN, data: { type: "openscience:projects", projects: [{ directory: "/secret", name: "旧私人项目" }] } }));
    expect(screen.queryByText("旧私人项目")).toBeNull();
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual(["/api/v1/auth/session"]);
  });

  it("允许游客切换真实模块页面，任务入口弹出登录表单", async () => {
    const fetch = guestPage();
    await screen.findByRole("button", { name: "游客账号菜单" });
    fireEvent.click(screen.getByRole("button", { name: "实验工具" }));
    await screen.findByRole("heading", { name: "实验工具" });
    fireEvent.click(screen.getByRole("button", { name: /材料发现.*展开/ }));
    fireEvent.click(screen.getByRole("button", { name: "数据库筛选" }));
    expect(await screen.findByTestId("database-filter-page")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "登录账号" }));
    expect(screen.getByRole("dialog", { name: "登录工作空间" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("请登录账号。");
    expect(fetch).toHaveBeenCalledOnce();
  });
});
