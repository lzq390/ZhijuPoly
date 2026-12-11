// @vitest-environment jsdom
import { useEffect, useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AccountMenu, AuthProvider, useAuth } from "./AuthProvider";
import { AUTH_OWNER_KEY, AUTH_SHARED_OWNER_KEY, AUTH_SYNC_KEY } from "./storage";
import * as browserStorage from "./storage";
import { GUEST_SESSION, type AuthSession } from "./session";
const mounted = vi.fn(); const unmounted = vi.fn();
const guest = vi.hoisted(() => ({ capture: null as (() => Promise<string>) | null }));
function account(id: string, mustChange = false): AuthSession {
  return { authenticated: true, user: { id, username: id, must_change_password: mustChange }, session_id: `session-${id}`, csrf_token: `csrf-${id}`, capabilities: {} };
}
const response = (value: unknown) => new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } });
function PrivateTree() {
  const auth = useAuth();
  const isGuest = auth?.status === "guest";
  const [draft, setDraft] = useState(auth?.guestDraft ?? "");
  const register = auth?.registerGuestCapture;
  useEffect(() => { mounted(); return () => unmounted(); }, []);
  useEffect(() => {
    if (!isGuest || !register) return;
    register(guest.capture ?? (() => Promise.resolve(draft)));
    return () => register(null);
  }, [isGuest, register, draft]);
  return <div>{isGuest ? <section>共享游客页面<span data-testid="guest-draft">{draft}</span><button onClick={() => setDraft("CCO")}>准备游客结构</button></section> : <>私人页面<iframe title="OpenScience" /></>}<AccountMenu /></div>;
}
function page() { return render(<AuthProvider><PrivateTree /></AuthProvider>); }
function openGuestLogin() {
  fireEvent.click(screen.getByRole("button", { name: "游客账号菜单" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "登录" }));
}
beforeEach(() => {
  guest.capture = null;
  localStorage.clear(); sessionStorage.clear(); mounted.mockClear(); unmounted.mockClear(); window.history.replaceState(null, "", "/?job_id=old-private");
  vi.stubGlobal("navigator", { locks: { request: (_name: string, _options: unknown, callback: () => Promise<unknown>) => callback() } });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it.each([[true,false],[false,false],[true,true]])("keeps a new isolated login private through preparation (ready=%s, layout=%s)", async (ready,layout) => {
  if (layout) {
    window.history.replaceState(null, "", "/research-tools");
    vi.stubEnv("VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL","true");
  }
  for (const key of ["VITE_OPENSCIENCE_PER_USER","VITE_OPENSCIENCE_REUSE_FRAME","VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL","VITE_OPENSCIENCE_WAIT_AT_LOGIN"])
    vi.stubEnv(key,"true");
  const member = {...account("member"), capabilities:{"openscience.use":true}};
  vi.stubGlobal("fetch",vi.fn().mockImplementation((url: string) =>
    Promise.resolve(response(url.endsWith("/login") ? member : GUEST_SESSION))));
  let finish: ((ready: boolean) => void) | undefined;
  function Member() {
    finish = useAuth()?.finishWorkspaceLogin;
    return <PrivateTree />;
  }
  render(<AuthProvider><Member /></AuthProvider>);
  await screen.findByRole("button",{name:"游客账号菜单"});
  openGuestLogin();
  fireEvent.change(screen.getByLabelText("用户名"),{target:{value:"member"}});
  fireEvent.change(screen.getByLabelText("密码"),{target:{value:"private-password"}});
  fireEvent.click(screen.getByRole("button",{name:"登录"}));
  await screen.findByText("正在准备智能助手");
  const portal = document.querySelector<HTMLElement>(".np-auth-workspace")!;
  expect(portal.hidden).toBe(!layout);
  expect(portal.hasAttribute("inert")).toBe(layout);
  expect(portal.getAttribute("aria-hidden")).toBe(layout ? "true" : null);
  fireEvent.keyDown(document, {key:"Escape"});
  fireEvent.click(screen.getByRole("dialog").parentElement!);
  expect(screen.queryByRole("button",{name:"账号菜单：member"})).toBeNull();
  act(() => finish!(ready));
  if (!ready) {
    await screen.findByText("智能助手暂时未就绪");
    expect(screen.queryByRole("button",{name:"账号菜单：member"})).toBeNull();
    fireEvent.click(screen.getByRole("button",{name:"先使用其他功能"}));
  }
  await screen.findByRole("button",{name:"账号菜单：member"});
  expect(portal.hasAttribute("inert")).toBe(false);
  expect(screen.queryByRole("dialog")).toBeNull();
});

it.each(["guest", "free", "member"] as const)("opens help without a login or subscription requirement for %s", async kind => {
  vi.stubEnv("VITE_REGISTRATION_ENABLED", "false");
  vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
  const session = kind === "guest" ? GUEST_SESSION : { ...account("guide-owner"), account_type: kind };
  const fetch = vi.fn().mockResolvedValue(response(session));
  vi.stubGlobal("fetch", fetch);
  const onOpenGuide = vi.fn();
  render(<AuthProvider><AccountMenu onOpenGuide={onOpenGuide} /></AuthProvider>);
  fireEvent.click(await screen.findByRole("button", { name: kind === "guest" ? "游客账号菜单" : "账号菜单：guide-owner" }));
  const help = screen.getByRole("menuitem", { name: "使用说明" });
  expect(screen.getAllByRole("menuitem")[0]).toBe(help);
  fireEvent.click(help);
  expect(onOpenGuide).toHaveBeenCalledOnce();
  expect(screen.queryByRole("menu", { name: "账号操作" })).toBeNull();
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/v1/auth/session"]);
});

it("keeps existing-account login available while registration is hidden, including direct register requests", async () => {
  vi.stubEnv("VITE_REGISTRATION_ENABLED", "false");
  vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
  const fetch = vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("/login") ? account("existing") : url.endsWith("/plans") ? { registration_enabled: true } : GUEST_SESSION)));
  vi.stubGlobal("fetch", fetch);
  function Entry() { const auth = useAuth(); return <><PrivateTree /><button onClick={() => auth?.register()}>直接请求注册</button></>; }
  render(<AuthProvider><Entry /></AuthProvider>);
  await screen.findByText("共享游客页面");
  fireEvent.click(screen.getByRole("button", { name: "直接请求注册" }));
  expect(screen.getByRole("dialog", { name: "登录工作空间" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "注册账号" })).toBeNull();
  expect(screen.queryByRole("button", { name: "创建账号" })).toBeNull();
  fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "existing" } });
  fireEvent.change(screen.getByLabelText("密码"), { target: { value: "existing-password" } });
  fireEvent.click(screen.getByRole("button", { name: "登录" }));
  await screen.findByText("私人页面");
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/v1/auth/session", "/api/v1/auth/login"]);
});

it("keeps usage and password changes available with both acquisition entries hidden", async () => {
  vi.stubEnv("VITE_REGISTRATION_ENABLED", "false"); vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
  const fetch = vi.fn().mockImplementation((url: string) => Promise.resolve(url.endsWith("/password") || url.endsWith("/logout") ? new Response(null, { status: 204 }) : response(account("existing"))));
  vi.stubGlobal("fetch", fetch); const usage = vi.fn(); const subscription = vi.fn();
  render(<AuthProvider><AccountMenu onOpenUsage={usage} onOpenSubscription={subscription} /></AuthProvider>);
  const trigger = await screen.findByRole("button", { name: "账号菜单：existing" });
  fireEvent.click(trigger);
  expect(screen.queryByRole("menuitem", { name: "会员订阅" })).toBeNull();
  expect(screen.getByRole("menuitem", { name: "退出登录" })).toBeTruthy();
  fireEvent.click(screen.getByRole("menuitem", { name: "我的用量" })); expect(usage).toHaveBeenCalledOnce();
  fireEvent.click(trigger); fireEvent.click(screen.getByRole("menuitem", { name: "修改密码" }));
  fireEvent.change(screen.getByLabelText("当前密码"), { target: { value: "old-password" } });
  fireEvent.change(screen.getByLabelText("新密码"), { target: { value: "new-password-long" } });
  fireEvent.change(screen.getByLabelText("确认新密码"), { target: { value: "new-password-long" } });
  fireEvent.click(screen.getByRole("button", { name: "修改密码并重新登录" }));
  await screen.findByRole("dialog", { name: "登录工作空间" });
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/password"))).toBe(true);
  expect(subscription).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: "注册账号" })).toBeNull();
});

it("still logs out when both acquisition entries are hidden", async () => {
  vi.stubEnv("VITE_REGISTRATION_ENABLED", "false"); vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
  const fetch = vi.fn().mockResolvedValueOnce(response(account("existing"))).mockResolvedValueOnce(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetch); page();
  fireEvent.click(await screen.findByRole("button", { name: "账号菜单：existing" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "退出登录" }));
  await screen.findByRole("button", { name: "游客账号菜单" });
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/v1/auth/session", "/api/v1/auth/logout"]);
});

it("explains denied service access without offering a hidden subscription", async () => {
  vi.stubEnv("VITE_SUBSCRIPTION_ENABLED", "false");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...account("ordinary"), account_type: "free" })));
  render(<AuthProvider><AccountMenu onOpenSubscription={vi.fn()} /></AuthProvider>);
  await screen.findByRole("button", { name: "账号菜单：ordinary" });
  act(() => { window.dispatchEvent(new Event("nexpoly:membership-required")); });
  expect(screen.getByRole("dialog", { name: "功能权限说明" })).toBeTruthy();
  expect(screen.getByRole("heading", { name: "当前账号暂无此功能权限" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "查看会员订阅" })).toBeNull();
  fireEvent.click(screen.getByText("关闭说明"));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("refreshes membership in the same session without clearing drafts or remounting the workspace", async () => {
  const free = { ...account("subscriber"), account_type: "free" as const };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(free)).mockResolvedValueOnce(response({ ...free, account_type: "member" })));
  function Draft() {
    const auth = useAuth(); const [value, setValue] = useState("");
    return <><input aria-label="工作草稿" value={value} onChange={event => setValue(event.target.value)} /><span>{auth?.session.account_type}</span><button onClick={() => void auth?.refreshSession()}>刷新会员</button></>;
  }
  render(<AuthProvider><Draft /></AuthProvider>);
  const draft = await screen.findByLabelText("工作草稿"); fireEvent.change(draft, { target: { value: "CCO" } });
  sessionStorage.setItem("nexpoly.private.draft", "retained");
  fireEvent.click(screen.getByRole("button", { name: "刷新会员" }));
  await screen.findByText("member");
  expect(screen.getByLabelText("工作草稿")).toBe(draft);
  expect((draft as HTMLInputElement).value).toBe("CCO");
  expect(sessionStorage.getItem("nexpoly.private.draft")).toBe("retained");
});

it("offers self-registration only when the server enables it and installs the returned ordinary session", async () => {
  const fetch = vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("/plans") ? { registration_enabled: true } : url.endsWith("/register") ? { ...account("new-user"), account_type: "free" } : GUEST_SESSION)));
  vi.stubGlobal("fetch", fetch); page(); await screen.findByText("共享游客页面"); openGuestLogin();
  fireEvent.click(screen.getByRole("button", { name: "注册账号" }));
  await screen.findByRole("button", { name: "创建账号" });
  fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "new-user" } });
  fireEvent.change(screen.getByLabelText("密码"), { target: { value: "long-password-123" } });
  fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "long-password-123" } });
  fireEvent.click(screen.getByRole("button", { name: "创建账号" }));
  await screen.findByText("私人页面");
  expect(fetch.mock.calls.find(([url]) => url.endsWith("/register"))?.[1].body).toBe(JSON.stringify({ username: "new-user", password: "long-password-123" }));
  expect(screen.getByText("普通账号")).toBeTruthy();
});

it("keeps the registration form unavailable when registration is disabled", async () => {
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("/plans") ? { registration_enabled: false } : GUEST_SESSION))));
  page(); await screen.findByText("共享游客页面"); openGuestLogin();
  fireEvent.click(screen.getByRole("button", { name: "注册账号" }));
  await screen.findByText(/自助注册暂未开放/);
  expect(screen.queryByRole("button", { name: "创建账号" })).toBeNull();
});
describe("identity boundary", () => {
  it("shows a guest sidebar account entry and only opens login on request", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(GUEST_SESSION)));
    page(); await screen.findByText("共享游客页面");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByLabelText("用户名")).toBeNull();
    openGuestLogin();
    expect(screen.getByRole("dialog", { name: "登录工作空间" })).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByLabelText("用户名"));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "游客账号菜单" }));
    expect(mounted).toHaveBeenCalledOnce();
  });
  it("shows normal login fields when Web Locks is unavailable on public HTTP", async () => {
    vi.stubGlobal("navigator", {});
    const fetch = vi.fn().mockResolvedValue(response(GUEST_SESSION));
    vi.stubGlobal("fetch", fetch);
    page(); await screen.findByText("共享游客页面");
    openGuestLogin();
    expect(screen.getByLabelText("用户名")).toBeTruthy();
    expect(screen.getByLabelText("密码")).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByLabelText("用户名"));
    expect(screen.queryByText(/SSH 隧道/)).toBeNull();
    expect(fetch).toHaveBeenCalledOnce();
  });
  it("opens the shared login form with a precise guest service prompt", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(GUEST_SESSION)));
    page(); await screen.findByText("共享游客页面");
    act(() => window.dispatchEvent(new Event("nexpoly:login-required")));
    expect(screen.getByRole("dialog", { name: "登录工作空间" })).toBeTruthy();
    expect(screen.getByRole("alert").textContent).toBe("请登录账号。");
  });
  it("supports keyboard navigation and dismissal in the account menu", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(account("a"))));
    page(); await screen.findByText("私人页面");
    const trigger = screen.getByRole("button", { name: "账号菜单：a" });
    fireEvent.keyDown(trigger, { key: "ArrowUp" });
    expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "修改密码" }));
    fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
    expect(document.activeElement).toBe(screen.getByRole("menuitem", { name: "退出登录" }));
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(document.activeElement).toBe(trigger);
    fireEvent.click(trigger);
    fireEvent.pointerDown(document.body);
    expect(screen.queryByRole("menu")).toBeNull();
  });
  it("waits for failed-session cleanup before reopening the same account on retry", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(account("a")))
      .mockRejectedValueOnce(new Error("service unavailable"))
      .mockResolvedValueOnce(response(account("a")));
    vi.stubGlobal("fetch", fetch);
    page(); await screen.findByText("私人页面");
    let finishCleanup!: () => void;
    const clear = vi.spyOn(browserStorage, "clearPrivateBrowserData")
      .mockImplementationOnce(() => new Promise(resolve => { finishCleanup = resolve; }));
    fireEvent.focus(window);
    await screen.findByRole("alert");
    await waitFor(() => expect(clear).toHaveBeenCalledOnce());
    fireEvent.click(screen.getByRole("button", { name: "重试" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(3));
    expect(screen.queryByText("私人页面")).toBeNull();
    await act(async () => { finishCleanup(); });
    await screen.findByText("私人页面");
    expect(clear).toHaveBeenCalledOnce();
  });
  it("does not submit an old login after a delayed guest capture and cross-tab account change", async () => {
    let complete!: (value: string) => void;
    const capture = vi.fn(() => new Promise<string>(resolve => { complete = resolve; }));
    guest.capture = capture;
    const fetch = vi.fn().mockResolvedValueOnce(response(GUEST_SESSION)).mockResolvedValueOnce(response(account("b")));
    vi.stubGlobal("fetch", fetch);
    page(); await screen.findByText("共享游客页面");
    openGuestLogin();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "a" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    expect(capture).toHaveBeenCalledOnce();
    fireEvent(window, new StorageEvent("storage", { key: AUTH_SYNC_KEY, newValue: "changed" }));
    await screen.findByText("b");
    await act(async () => { complete("old-guest-draft"); });
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(screen.getByText("b")).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "导入本次游客画板" })).toBeNull();
  });
  it("waits for identity before mounting the shared guest tree without OpenScience", async () => {
    let resolve!: (response: Response) => void;
    const fetch = vi.fn((_url: RequestInfo | URL) => new Promise<Response>(done => { resolve = done; })); vi.stubGlobal("fetch", fetch);
    page(); expect(mounted).not.toHaveBeenCalled(); expect(document.querySelector("iframe")).toBeNull();
    await act(async () => resolve(response(GUEST_SESSION)));
    expect(await screen.findByText("共享游客页面")).toBeTruthy(); expect(mounted).toHaveBeenCalledOnce();
    expect(document.querySelector("iframe")).toBeNull();
    expect(fetch).toHaveBeenCalledOnce(); expect(String(fetch.mock.calls[0][0])).toBe("/api/v1/auth/session");
    expect(window.location.search).toBe("");
  });
  it("clears legacy unowned storage before allowing an authenticated workspace", async () => {
    localStorage.setItem("polyprop.pdfSimilarityDemo.uploadHistory", "private"); sessionStorage.setItem("nexpoly:md-simulation:draft", "private"); localStorage.setItem("unrelated", "keep");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(account("a")))); page();
    await screen.findByText("私人页面"); expect(localStorage.getItem("polyprop.pdfSimilarityDemo.uploadHistory")).toBeNull();
    expect(sessionStorage.getItem("nexpoly:md-simulation:draft")).toBeNull(); expect(localStorage.getItem("unrelated")).toBe("keep");
  });
  it("preserves verified shared history in a new tab only after the same HTTP session is confirmed", async () => {
    let finish!: (value: Response) => void;
    const fetch = vi.fn().mockResolvedValueOnce(response(account("a")))
      .mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }));
    vi.stubGlobal("fetch", fetch);
    const first = page(); await screen.findByText("私人页面");
    expect(localStorage.getItem(AUTH_SHARED_OWNER_KEY)).toBe("a:session-a");
    localStorage.setItem("polyprop.pdfSimilarityDemo.uploadHistory", "a-private-history");
    first.unmount(); sessionStorage.clear();
    sessionStorage.setItem("nexpoly:md-simulation:draft", "unowned-tab-draft");
    sessionStorage.setItem("unrelated", "keep");
    const clear = vi.spyOn(browserStorage, "clearPrivateBrowserData");
    page();
    expect(screen.queryByText("私人页面")).toBeNull();
    await act(async () => { finish(response(account("a"))); });
    await screen.findByText("私人页面");
    expect(clear).not.toHaveBeenCalled();
    expect(localStorage.getItem("polyprop.pdfSimilarityDemo.uploadHistory")).toBe("a-private-history");
    expect(sessionStorage.getItem("nexpoly:md-simulation:draft")).toBeNull();
    expect(sessionStorage.getItem("unrelated")).toBe("keep");
    expect(sessionStorage.getItem(AUTH_OWNER_KEY)).toBe("a:session-a");
  });
  it.each([
    { name: "different account", next: account("b"), tabOwner: null, sharedOwner: "a:session-a" },
    { name: "same account with a new session", next: { ...account("a"), session_id: "session-a-new" }, tabOwner: null, sharedOwner: "a:session-a" },
    { name: "guest", next: GUEST_SESSION, tabOwner: null, sharedOwner: "a:session-a" },
    { name: "conflicting tab owner", next: account("a"), tabOwner: "b:session-b", sharedOwner: "a:session-a" },
    { name: "known guest tab", next: account("a"), tabOwner: "", sharedOwner: "a:session-a" },
    { name: "missing shared proof", next: account("a"), tabOwner: null, sharedOwner: null },
    { name: "malformed shared proof", next: account("a"), tabOwner: null, sharedOwner: "a" },
  ])("clears uncertain or changed shared ownership: $name", async ({ next, tabOwner, sharedOwner }) => {
    if (tabOwner !== null) sessionStorage.setItem(AUTH_OWNER_KEY, tabOwner);
    if (sharedOwner !== null) localStorage.setItem(AUTH_SHARED_OWNER_KEY, sharedOwner);
    localStorage.setItem("polyprop.pdfSimilarityDemo.uploadHistory", "old-private-history");
    sessionStorage.setItem("nexpoly:md-simulation:draft", "old-private-draft");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(next)));
    const clear = vi.spyOn(browserStorage, "clearPrivateBrowserData");
    page(); await screen.findByText(next.authenticated ? "私人页面" : "共享游客页面");
    expect(clear).toHaveBeenCalledOnce();
    expect(localStorage.getItem("polyprop.pdfSimilarityDemo.uploadHistory")).toBeNull();
    expect(sessionStorage.getItem("nexpoly:md-simulation:draft")).toBeNull();
    expect(localStorage.getItem(AUTH_SHARED_OWNER_KEY)).toBe(next.authenticated ? `${next.user!.id}:${next.session_id}` : null);
  });
  it("removes shared ownership proof when verification fails before a new tab opens", async () => {
    localStorage.setItem(AUTH_SHARED_OWNER_KEY, "a:session-a");
    localStorage.setItem("polyprop.pdfSimilarityDemo.uploadHistory", "a-private-history");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("service unavailable")));
    page(); await screen.findByRole("alert");
    await waitFor(() => expect(localStorage.getItem(AUTH_SHARED_OWNER_KEY)).toBeNull());
    expect(localStorage.getItem("polyprop.pdfSimilarityDemo.uploadHistory")).toBeNull();
    expect(screen.queryByText("私人页面")).toBeNull();
  });
  it("unmounts all private state and clears drafts on logout before showing guest", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(account("a"))).mockResolvedValueOnce(new Response(null, { status: 204 })); vi.stubGlobal("fetch", fetch);
    page(); await screen.findByText("私人页面"); sessionStorage.setItem("nexpoly.assistant.tg.session.v2", "a-secret");
    fireEvent.click(screen.getByRole("button", { name: "账号菜单：a" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "退出登录" }));
    await screen.findByText("共享游客页面"); expect(unmounted).toHaveBeenCalledOnce(); expect(document.querySelector("iframe")).toBeNull();
    expect(sessionStorage.getItem("nexpoly.assistant.tg.session.v2")).toBeNull(); expect(window.location.search).toBe("");
    const init = fetch.mock.calls[1][1]; expect(init.headers.get("X-CSRF-Token")).toBe("csrf-a");
  });
  it("handles a different account from another tab by remounting a clean private tree", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(account("a"))).mockResolvedValueOnce(response(account("b"))); vi.stubGlobal("fetch", fetch);
    page(); await screen.findByText("a"); await waitFor(() => expect(mounted).toHaveBeenCalledOnce()); sessionStorage.setItem("nexpoly:monomer-md-simulation:draft", "a-secret");
    fireEvent(window, new StorageEvent("storage", { key: AUTH_SYNC_KEY, newValue: "changed" }));
    await screen.findByText("b"); await waitFor(() => expect(mounted).toHaveBeenCalledTimes(2)); expect(unmounted).toHaveBeenCalledOnce();
    expect(sessionStorage.getItem("nexpoly:monomer-md-simulation:draft")).toBeNull();
  });
  it("requires initial password change before mounting any private page", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(account("a", true)))); page();
    await screen.findByRole("heading", { name: "修改密码" }); expect(mounted).not.toHaveBeenCalled(); expect(document.querySelector("iframe")).toBeNull();
  });
  it("keeps the workspace closed on authentication service failure and clears private storage", async () => {
    sessionStorage.setItem("nexpoly:md-simulation:draft", "private");
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("service unavailable"))); page();
    await screen.findByRole("alert"); expect(mounted).not.toHaveBeenCalled();
    await waitFor(() => expect(sessionStorage.getItem("nexpoly:md-simulation:draft")).toBeNull());
  });
  it("preserves the guest draft after an unsuccessful login", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(GUEST_SESSION)).mockResolvedValueOnce(new Response('{"detail":"账号或密码错误"}', { status: 401 }))); page();
    fireEvent.click(await screen.findByRole("button", { name: "准备游客结构" }));
    openGuestLogin();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "a" } }); fireEvent.change(screen.getByLabelText("密码"), { target: { value: "wrong" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    await screen.findByRole("alert"); expect(screen.getByTestId("guest-draft").textContent).toBe("CCO"); expect(mounted).toHaveBeenCalledTimes(2);
  });
  it("waits for the next login before offering draft import after mandatory password change", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(GUEST_SESSION)).mockResolvedValueOnce(response(account("a", true))).mockResolvedValueOnce(new Response(null, { status: 204 })));
    page(); fireEvent.click(await screen.findByRole("button", { name: "准备游客结构" }));
    openGuestLogin();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "a" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "initial-password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    await screen.findByRole("heading", { name: "修改密码" });
    fireEvent.change(screen.getByLabelText("当前密码"), { target: { value: "initial-password" } });
    fireEvent.change(screen.getByLabelText("新密码"), { target: { value: "new-password-long" } });
    fireEvent.change(screen.getByLabelText("确认新密码"), { target: { value: "new-password-long" } });
    fireEvent.click(screen.getByRole("button", { name: "修改密码并重新登录" }));
    await screen.findByText("共享游客页面");
    expect(screen.queryByRole("heading", { name: "导入本次游客画板" })).toBeNull();
    expect(screen.getByTestId("guest-draft").textContent).toBe("CCO");
    expect(screen.getByLabelText("用户名")).toBeTruthy();
  });
  it("requires explicit confirmation before carrying a guest structure into an account", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(GUEST_SESSION)).mockResolvedValueOnce(response(account("a")))); page();
    fireEvent.click(await screen.findByRole("button", { name: "准备游客结构" }));
    openGuestLogin();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "a" } }); fireEvent.change(screen.getByLabelText("密码"), { target: { value: "password" } });
    fireEvent.click(screen.getByRole("button", { name: "登录" }));
    await screen.findByRole("heading", { name: "导入本次游客画板" });
    await waitFor(() => { expect(mounted).toHaveBeenCalledOnce(); expect(unmounted).toHaveBeenCalledOnce(); });
    fireEvent.click(screen.getByRole("button", { name: "从空白开始" })); await screen.findByText("私人页面");
  });
});


describe("personal usage account entry", () => {
  it("opens usage via the supplied guarded navigation callback and closes the menu", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(account("usage-owner"))));
    const onOpenUsage = vi.fn();
    render(<AuthProvider><AccountMenu onOpenUsage={onOpenUsage} /></AuthProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "账号菜单：usage-owner" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "我的用量" }));
    expect(onOpenUsage).toHaveBeenCalledOnce(); expect(screen.queryByRole("menu")).toBeNull();
  });
  it("keeps the private usage menu hidden from guests", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(GUEST_SESSION)));
    render(<AuthProvider><AccountMenu onOpenUsage={vi.fn()} /></AuthProvider>);
    fireEvent.click(await screen.findByRole("button", { name: "游客账号菜单" }));
    expect(screen.queryByRole("menuitem", { name: "我的用量" })).toBeNull();
  });
});
