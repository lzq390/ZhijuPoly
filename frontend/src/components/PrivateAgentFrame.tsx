import { useEffect, useRef, useState, type Ref, type RefObject } from "react";
import { assertSessionEpoch, getSessionEpoch, onSessionRetired, privateFetch } from "../auth/session";
import { withAuthMutationLock } from "../auth/authMutationLock";
import { randomId } from "../auth/randomId";
import { AUTH_BROWSER_ID_KEY } from "../auth/storage";
import { privateWorkspaceEnabled } from "../auth/workspaceAccess";

export type PreparedWorkspaceEntry = { commit: () => void; cancel: () => void };
export type WorkspaceEntryRef = RefObject<((trigger?: HTMLElement) => PreparedWorkspaceEntry | null) | null>;

// The portal owns the fade and selection, while the private renderer owns its
// editor. A focus request can cross this boundary only once per user navigation.
function focusAfterReveal(frame: HTMLIFrameElement, trigger: HTMLElement, send: () => void) {
  const main = frame.closest("main");
  if (!main || document.activeElement !== trigger) return null;
  const controller = new AbortController();
  let granted = false;
  const check = () => {
    if (!granted || controller.signal.aborted || document.hidden ||
        !frame.closest('[data-module-content="home"][data-module-phase="idle"]') ||
        main.getAttribute("aria-busy") !== "false" || frame.closest('[hidden],[inert],[aria-hidden="true"]')) return;
    if (document.activeElement === trigger || document.activeElement === main) send();
    cancel();
  };
  const observer = new MutationObserver(check);
  function cancel() {
    observer.disconnect();
    controller.abort();
  }
  const intentChanged = (event: Event) => { if (event.isTrusted) cancel(); };
  const options = {capture: true, signal: controller.signal};
  // Changing browser windows can leave the tab visible and its activeElement unchanged.
  window.addEventListener("blur", cancel, {signal: controller.signal});
  document.addEventListener("pointerdown", intentChanged, options);
  document.addEventListener("keydown", intentChanged, options);
  document.addEventListener("focusin", event => {
    if (event.target !== trigger && event.target !== main) cancel();
  }, options);
  observer.observe(main, {subtree:true, attributes:true,
    attributeFilter:["data-module-content","data-module-phase","aria-busy","hidden","inert","aria-hidden"]});
  return {cancel, grant() { granted = true; check(); }};
}

type Props = {
  url: string;
  homeRequest?: number;
  takeTicket?: () => PreparedWorkspaceTicket | null;
  iframeRef?: Ref<HTMLIFrameElement>;
  entryRef?: WorkspaceEntryRef;
  onLoad?: () => void;
  onVerified?: () => void;
  onUnavailable?: () => void;
  onLoginPreparation?: (ready: boolean) => void;
};

export { privateWorkspaceEnabled };
export const reusePrivateWorkspace = () => privateWorkspaceEnabled() && import.meta.env.VITE_OPENSCIENCE_REUSE_FRAME === "true";
export const preloadWorkspaceAtLogin = () => reusePrivateWorkspace() && import.meta.env.VITE_OPENSCIENCE_LOGIN_PRELOAD_TRIAL === "true";
export const earlyWorkspaceEntryEnabled = () => preloadWorkspaceAtLogin() && import.meta.env.VITE_OPENSCIENCE_EARLY_ENTRY_CHECK_TRIAL === "true";
export const waitForWorkspaceAtLogin = () => preloadWorkspaceAtLogin() && import.meta.env.VITE_OPENSCIENCE_WAIT_AT_LOGIN === "true";

function browserGroup(signal: AbortSignal) {
  return withAuthMutationLock(async () => {
    const existing = localStorage.getItem(AUTH_BROWSER_ID_KEY);
    if (existing && /^[0-9a-f-]{36}$/.test(existing)) return existing;
    const id = randomId();
    localStorage.setItem(AUTH_BROWSER_ID_KEY, id);
    return id;
  }, signal);
}

async function requestWorkspaceTicket(signal: AbortSignal, epoch: number) {
  const browser = await browserGroup(signal);
  signal.throwIfAborted();
  assertSessionEpoch(epoch);
  const response = await privateFetch(`${import.meta.env.VITE_API_BASE_URL ?? "/api/v1"}/openscience/workspace-ticket`, {
    method: "POST", body: "{}", headers: { "Content-Type": "application/json" }, signal,
  });
  if (!response.ok) {
    await response.text();
    throw new Error(response.status === 403 ? "当前账号未获准使用此工作区。" : "无法取得工作区票据，请重试。");
  }
  const data = await response.json();
  return { browser, data };
}

export function prepareWorkspaceTicket() {
  const controller = new AbortController();
  const epoch = getSessionEpoch();
  const result = requestWorkspaceTicket(controller.signal, epoch);
  // A cancelled navigation may have no frame to observe its rejection.
  void result.catch(() => {});
  return { controller, epoch, result };
}

export type PreparedWorkspaceTicket = ReturnType<typeof prepareWorkspaceTicket>;

export function PrivateAgentFrame({ url, homeRequest, takeTicket, iframeRef, entryRef, onLoad, onVerified, onUnavailable, onLoginPreparation }: Props) {
  const reusable = homeRequest !== undefined;
  const frame = useRef<HTMLIFrameElement | null>(null);
  const [name] = useState(() => "nexpoly-agent-" + randomId());
  const [destination, setDestination] = useState("");
  const [error, setError] = useState("");
  const [cleanupUrl, setCleanupUrl] = useState("");
  const [attempt, setAttempt] = useState(0);
  const currentHomeRequest = useRef(homeRequest ?? 0);
  currentHomeRequest.current = homeRequest ?? 0;
  const [confirmedRequest, setConfirmedRequest] = useState<number | null>(null);
  const unavailable = useRef(onUnavailable);
  unavailable.current = onUnavailable;
  const verified = useRef(onVerified);
  verified.current = onVerified;
  const loginPreparation = useRef(onLoginPreparation);
  loginPreparation.current = onLoginPreparation;
  const verifyLoadedFrame = useRef<(navigation?: boolean) => void>(() => {});
  useEffect(() => {
    let controller = new AbortController();
    const origin = new URL(url).origin;
    const base = import.meta.env.VITE_DEV9001_HTTP === "1" ? origin + "/assistant/" : origin;
    let handoff = "";
    let context = "";
    let released = false;
    let visibilityNonce = "";
    let preparationNonce = "";
    let checkingRequest = currentHomeRequest.current;
    let lastHomeRequest = checkingRequest;
    let active = true;
    let cleanupOnly = false;
    const epoch = getSessionEpoch();
    let supportsEarlyEntry = false;
    let editorFocus: ReturnType<typeof focusAfterReveal> = null;
    let pendingEntry: { nonce: string; prior: number; committed: boolean; started: number } | null = null;
    const earlyEntry = reusable && entryRef && earlyWorkspaceEntryEnabled();
    const discardEntry = () => {
      editorFocus?.cancel();
      editorFocus = null;
      if (!pendingEntry) return;
      frame.current?.contentWindow?.postMessage({
        type: "nexpoly:openscience:cancel-entry", page_context: context, nonce: pendingEntry.nonce,
      }, origin);
      pendingEntry = null;
    };
    const prepareEntry = (trigger?: HTMLElement): PreparedWorkspaceEntry | null => {
      if (!active || !supportsEarlyEntry || visibilityNonce || !context || cleanupOnly || document.hidden ||
          !frame.current?.contentWindow || getSessionEpoch() !== epoch) return null;
      discardEntry();
      const entry = { nonce: randomId(), prior: currentHomeRequest.current, committed: false, started: performance.now() };
      pendingEntry = entry;
      if (trigger) editorFocus = focusAfterReveal(frame.current, trigger, () => {
        if (active && !cleanupOnly && getSessionEpoch() === epoch && currentHomeRequest.current === entry.prior + 1) {
          frame.current?.contentWindow?.postMessage({type:"nexpoly:openscience:focus-editor",page_context:context,nonce:entry.nonce},origin);
        }
      });
      frame.current.contentWindow.postMessage({
        type: "nexpoly:openscience:prepare-entry", page_context: context, nonce: entry.nonce,
      }, origin);
      return {
        commit: () => { if (pendingEntry === entry) entry.committed = true; },
        cancel: () => { if (pendingEntry === entry) discardEntry(); },
      };
    };
    if (earlyEntry) entryRef.current = prepareEntry;
    const fail = (message: string) => {
      if (!active) return;
      active = false;
      discardEntry();
      controller.abort();
      clearTimeout(timeout);
      setError(message);
      setCleanupUrl("");
      unavailable.current?.();
      loginPreparation.current?.(false);
    };
    const timedOut = () => fail("工作区启动超时，请重试。");
    let timeout = window.setTimeout(timedOut, 60_000);
    function receive(event: MessageEvent) {
      if (!active || !frame.current || event.origin !== origin || event.source !== frame.current.contentWindow) return;
      const data = event.data;
      if (!data || typeof data !== "object") return;
      if (context && data.page_context === context && preparationNonce && data.nonce === preparationNonce &&
          (data.type === "nexpoly:openscience:login-prepared" || data.type === "nexpoly:openscience:login-unavailable")) {
        preparationNonce = "";
        if (!document.hidden) loginPreparation.current?.(data.type === "nexpoly:openscience:login-prepared");
        return;
      }
      if (context && data.type === "nexpoly:openscience:verified" && data.page_context === context &&
          visibilityNonce && data.nonce === visibilityNonce && checkingRequest === currentHomeRequest.current && !document.hidden) {
        if (earlyEntry && getSessionEpoch() !== epoch) return;
        if (pendingEntry?.nonce === visibilityNonce) {
          const entry = pendingEntry;
          pendingEntry = null;
          // A backgrounded or overloaded parent may receive a successful child message too late.
          if (!Number.isFinite(data.valid_until_ms) || data.valid_until_ms <= Date.now() ||
              performance.now() - entry.started >= 20_000) {
            verify();
            return;
          }
          editorFocus?.grant();
        }
        supportsEarlyEntry = data.phased_entry_check === true;
        if (!cleanupOnly && loginPreparation.current && !preparationNonce) {
          preparationNonce = visibilityNonce;
          frame.current.contentWindow?.postMessage({type:"nexpoly:openscience:prepare-login",page_context:context,nonce:preparationNonce},origin);
        }
        visibilityNonce = "";
        clearTimeout(timeout);
        if (!cleanupOnly) {
          if (reusable && checkingRequest !== lastHomeRequest) {
            // Local timing boundary after this entry's nonce and validity checks.
            // No capability or page identifier leaves the authorization handler.
            frame.current.dispatchEvent(new Event("nexpoly:workspace-entry-authorized", { bubbles: true }));
          }
          lastHomeRequest = checkingRequest;
          if (reusable) setConfirmedRequest(checkingRequest);
          verified.current?.();
        }
        return;
      }
      if (context && data.type === "nexpoly:openscience:expired" && data.page_context === context) {
        fail("工作区授权已失效，请重新验证。");
      }
      if (context || !handoff || handoff !== data.handoff_id) return;
      if (data.type === "nexpoly:openscience:cleanup" && typeof data.page_context === "string" && data.page_context) {
        context = data.page_context;
        cleanupOnly = true;
        clearTimeout(timeout);
        const target = new URL("_nexpoly/cleanup", base);
        target.searchParams.set("np_page", context);
        setCleanupUrl(target.href);
        unavailable.current?.();
        loginPreparation.current?.(false);
        return;
      }
      if (data.type === "nexpoly:openscience:error") {
        if (data.reason === "workspace_capacity") fail("工作区容量已满，请稍后重试。");
        else if (data.reason === "workspace_timeout") timedOut();
        else if (data.reason === "workspace_unavailable" || data.reason === "workspace_transport_unavailable")
          fail("工作区暂时不可用，请稍后重试。");
        else fail("工作区授权失败，请重试。");
      }
      if (data.type === "nexpoly:openscience:ready" && typeof data.page_context === "string" && data.page_context) {
        context = data.page_context;
        const target = new URL(url);
        target.searchParams.set("np_page", context);
        clearTimeout(timeout);
        if (reusable) timeout = window.setTimeout(timedOut, 60_000);
        setDestination(target.href);  // This navigation originates in the trusted parent.
      }
    }
    const conceal = () => {
      discardEntry();
      supportsEarlyEntry = false;
      visibilityNonce = "";
      preparationNonce = "";
      if (reusable) setConfirmedRequest(null);
      unavailable.current?.();
    };
    const release = () => {
      if (!context || released) return;
      released = true;
      const endpoint = new URL("_nexpoly/auth/leave", base).href;
      const body = new URLSearchParams({page_context: context});
      if (navigator.sendBeacon?.(endpoint, body)) return;
      void fetch(endpoint, {method: "POST", credentials: "include", mode: "no-cors", keepalive: true, body}).catch(() => {});
    };
    const pageHide = (event: PageTransitionEvent) => { conceal(); if (!event.persisted) release(); };
    const verify = (navigation = false) => {
      if (!active || !context || document.hidden) return;
      preparationNonce = "";
      checkingRequest = currentHomeRequest.current;
      const usePrepared = navigation && pendingEntry?.committed &&
        checkingRequest === pendingEntry.prior + 1 && getSessionEpoch() === epoch;
      if (!usePrepared) discardEntry();
      visibilityNonce = (usePrepared && pendingEntry) ? pendingEntry.nonce : randomId();
      // Returning to the same tab or a cached page also hides the frame until a fresh reply.
      if (reusable && !cleanupOnly) {
        clearTimeout(timeout);
        timeout = window.setTimeout(timedOut, 60_000);
      }
      frame.current?.contentWindow?.postMessage({
        type: usePrepared ? "nexpoly:openscience:commit-entry" : "nexpoly:openscience:recheck",
        page_context: context, nonce: visibilityNonce,
        ...(preloadWorkspaceAtLogin() && { freshAuthorization: true }),
        ...(reusable && {returnHome: !cleanupOnly && checkingRequest !== lastHomeRequest}),
      }, origin);
    };
    verifyLoadedFrame.current = verify;
    const retire = earlyEntry ? onSessionRetired(() => fail("工作区授权已失效，请重新验证。")) : undefined;
    const visibility = () => { if (document.hidden) conceal(); else verify(); };
    const restored = (event: PageTransitionEvent) => { if (event.persisted) verify(); };
    window.addEventListener("message", receive);
    window.addEventListener("pagehide", pageHide);
    window.addEventListener("pageshow", restored);
    document.addEventListener("visibilitychange", visibility);
    void (async () => {
      // StrictMode reconnects mount effects synchronously. Only the live frame
      // may claim the ticket that its owner's navigation has already requested.
      await Promise.resolve();
      if (!active) return;
      const prepared = takeTicket?.();
      if (prepared) controller = prepared.controller;
      const epoch = prepared?.epoch ?? getSessionEpoch();
      const { browser, data } = await (prepared?.result ?? requestWorkspaceTicket(controller.signal, epoch));
      assertSessionEpoch(epoch);
      if (!active || !frame.current) return;
      const exchange = new URL("_nexpoly/auth/exchange", base);
      if (data.exchange_url !== exchange.href || !data.ticket || !data.handoff_id) throw new Error("工作区来源验证失败。");
      // Ticket redemption still starts immediately. Only the hidden frame's
      // wait for an authorized, ready workspace uses the supervisor's budget.
      if (Number.isInteger(data.startup_timeout_seconds) && data.startup_timeout_seconds > 0 && data.startup_timeout_seconds <= 605) {
        clearTimeout(timeout);
        timeout = window.setTimeout(timedOut, (data.startup_timeout_seconds + 10) * 1000);
      }
      handoff = data.handoff_id;
      const form = document.createElement("form");
      form.method = "POST";
      form.action = exchange.href;
      form.target = name;
      for (const [key, value] of Object.entries({ticket: String(data.ticket), handoff_id: handoff, browser_id: browser})) {
        const input = document.createElement("input");
        input.type = "hidden"; input.name = key; input.value = value;
        form.append(input);
      }
      document.body.append(form);
      try { form.submit(); } finally { form.remove(); }
    })().catch(e => fail(e instanceof Error ? e.message : "工作区启动失败，请重试。"));
    return () => {
      release();
      discardEntry();
      retire?.();
      if (entryRef?.current === prepareEntry) entryRef.current = null;
      active = false;
      controller.abort();
      clearTimeout(timeout);
      window.removeEventListener("message", receive);
      window.removeEventListener("pagehide", pageHide);
      window.removeEventListener("pageshow", restored);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [attempt, name, url, reusable, takeTicket, entryRef]);
  useEffect(() => { if (homeRequest !== undefined) verifyLoadedFrame.current(true); }, [homeRequest]);
  const waiting = !cleanupUrl && (!destination || (reusable && confirmedRequest !== homeRequest));
  return <>
    {(error || cleanupUrl) && <div role="alert">{error || "工作区容量已满，请稍后重试。"}
      {cleanupUrl && !destination && <button onClick={() => setDestination(cleanupUrl)}>清理我的项目文件</button>}
      {" "}<button onClick={() => {
        setError(""); setDestination(""); setConfirmedRequest(null); setCleanupUrl(""); setAttempt(value => value + 1);
      }}>重试</button></div>}
    {!error && <>
      {waiting && <div role="status">正在启动个人工作区…</div>}
      <iframe name={name} ref={element => {
        frame.current = element;
        if (typeof iframeRef === "function") iframeRef(element);
        else if (iframeRef) iframeRef.current = element;
      }} title={cleanupUrl ? "我的项目文件" : "智聚万物智能体工作台"} hidden={!destination || waiting} referrerPolicy="origin"
        src={destination || "about:blank"} onLoad={() => {
          if (destination) {
            verifyLoadedFrame.current();
            if (!cleanupUrl && !reusable) onLoad?.();
          }
        }}
        className={`np-member-conversation__workspace ${reusable ? "" : "block "}w-full border-0 bg-white`} />
    </>}
  </>;
}
