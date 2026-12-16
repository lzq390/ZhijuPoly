// Runs synchronously in the dedicated Agent origin before OpenScience starts.
(() => {
  const key = "np_page";
  const current = new URL(location.href);
  // The history entry belongs to this document. Never recover a different
  // document's context from a shared cookie or another tab's storage.
  const page = current.searchParams.get(key) || history.state?.npPage;
  const nativeFetch = window.fetch.bind(window);
  // An iframe refresh after an SPA transition may have an empty referrer.
  // Preserve the parent associated with this page, scoped to its history entry.
  const savedParent = page && history.state?.npPage === page && history.state.npParent;
  const parentOrigin = savedParent || (document.referrer ? new URL(document.referrer).origin : null);
  const phasedEntry = document.currentScript?.dataset.npPhasedEntry === "1";
  let entry;
  const retiredEntries = new Set();
  let expired = false;
  function expire() {
    if (expired) return;
    expired = true;
    entry?.controller?.abort();
    document.documentElement.style.visibility = "hidden";
    if (parentOrigin && parent !== window) {
      parent.postMessage({ type: "nexpoly:openscience:expired", page_context: page }, parentOrigin);
    }
    // Replace the document and terminate the old app and its running listeners.
    location.replace("/_nexpoly/expired");
  }
  document.documentElement.style.visibility = "hidden";
  if (!page) { expire(); return; }
  const initialState = history.state;
  history.replaceState({ ...initialState, npPage: page, npParent: parentOrigin }, "");
  for (const method of ["pushState", "replaceState"]) {
    const original = history[method].bind(history);
    history[method] = (state, unused, url) => original({ ...state, npPage: page, npParent: parentOrigin }, unused, url);
  }
  // The pinned UI stores local recents, drafts and settings in Web Storage.
  // Give every loaded document its own ephemeral store, including old tabs.
  function privateStorage() {
    const values = new Map();
    return {
      get length() { return values.size; },
      key: index => Array.from(values.keys())[index] ?? null,
      getItem: key => values.get(String(key)) ?? null,
      setItem: (key, value) => { values.set(String(key), String(value)); },
      removeItem: key => { values.delete(String(key)); },
      clear: () => values.clear(),
    };
  }
  for (const name of ["localStorage", "sessionStorage"]) {
    Object.defineProperty(window, name, { value: privateStorage(), configurable: false });
  }

  function isPrivateUrl(url) {
    return url.origin === location.origin && /^\/(?:openscience-api|api|knowledge-api)(?:\/|$)/.test(url.pathname);
  }
  const privateUrl = input => new URL(input instanceof Request ? input.url : input, location.href);
  window.fetch = async (input, init) => {
    const url = privateUrl(input);
    if (!isPrivateUrl(url)) return nativeFetch(input, init);
    if (expired) throw new Error("Workspace authorization expired");
    const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
    headers.set("X-Nexpoly-Page", page);
    const response = await nativeFetch(input, { ...init, headers, credentials: "same-origin", cache: "no-store" });
    if (response.status === 401) expire();
    return response;
  };

  const scopedUrl = input => {
    const url = privateUrl(input);
    if (isPrivateUrl(url)) url.searchParams.set(key, page);
    return url.href;
  };
  const nativeXhrOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url, ...rest) {
    nativeXhrOpen.call(this, method, url, ...rest);
    if (isPrivateUrl(privateUrl(url))) this.setRequestHeader("X-Nexpoly-Page", page);
  };
  // Embedded attachment previews can use native image/media requests rather
  // than fetch. Scope only private API destinations before the request starts.
  for (const type of [HTMLImageElement, HTMLMediaElement, HTMLSourceElement]) {
    const descriptor = Object.getOwnPropertyDescriptor(type.prototype, "src");
    if (descriptor?.set) {
      Object.defineProperty(type.prototype, "src", {
        ...descriptor, set(value) { descriptor.set.call(this, scopedUrl(value)); },
      });
    }
  }
  const nativeSetAttribute = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function(name, value) {
    if (name.toLowerCase() === "src" && ["IMG", "AUDIO", "VIDEO", "SOURCE"].includes(this.tagName)) {
      value = scopedUrl(value);
    }
    return nativeSetAttribute.call(this, name, value);
  };
  if (window.EventSource) {
    const Native = window.EventSource;
    window.EventSource = class extends Native {
      constructor(url, options) { super(scopedUrl(url), options); }
    };
  }
  // Downloads opened by the browser cannot attach fetch headers.
  document.addEventListener("click", event => {
    const link = event.target instanceof Element && event.target.closest("a[href]");
    if (link && isPrivateUrl(privateUrl(link.href))) link.href = scopedUrl(link.href);
  }, true);
  const open = window.open.bind(window);
  window.open = (url, ...rest) => open(url ? scopedUrl(url) : url, ...rest);

  let deadline = performance.now() + 20000;
  let timer;
  let counter = 0;
  let parentNonce = "";
  let freshEntry = false;
  let returnHome = false;
  function arm() {
    clearTimeout(timer);
    timer = setTimeout(expire, Math.max(0, deadline - performance.now()));
  }
  function acknowledge(nonce, home, validUntil) {
    if (home && location.pathname !== "/") {
      history.replaceState(history.state, "", "/");
      window.dispatchEvent(new PopStateEvent("popstate", {state: history.state}));
    }
    parent.postMessage({ type: "nexpoly:openscience:verified", page_context: page, nonce,
      ...(phasedEntry && {phased_entry_check:true}),
      ...(validUntil !== undefined && {valid_until_ms:validUntil}) }, parentOrigin);
  }
  function discardEntry(state) {
    if (!entry) return;
    entry.controller?.abort();
    if (state === "cancelled") retireEntry(entry.nonce);
    entry = {nonce:entry.nonce,state};
  }
  function retireEntry(nonce) {
    retiredEntries.add(nonce);
    if (retiredEntries.size > 64) retiredEntries.delete(retiredEntries.values().next().value);
  }
  function finishEntry(attempt) {
    if (expired || document.hidden || entry !== attempt || !attempt.commit || attempt.state !== "ready") return;
    const remaining = Math.min(attempt.until - Date.now(), attempt.monoUntil - performance.now());
    if (!(remaining > 0)) {
      // The speculative check failed or expired before use. Commit gets its own fresh attempt.
      if (attempt.startedOnCommit) return expire();
      return startEntry(attempt.nonce, true, attempt.home);
    }
    deadline = performance.now() + Math.min(20000, remaining);
    arm();
    attempt.state = "consumed";
    retireEntry(attempt.nonce);
    document.documentElement.style.visibility = "";
    acknowledge(attempt.nonce, attempt.home, Math.floor(Math.min(attempt.until, Date.now()+remaining)));
  }
  async function startEntry(nonce, commit, home) {
    if (entry?.nonce !== nonce) discardEntry("cancelled");
    else entry.controller?.abort();
    parentNonce = "";
    freshEntry = false;
    returnHome = false;
    const controller = new AbortController();
    const attempt = entry = {nonce,controller,commit,home,startedOnCommit:commit,state:"checking",until:0,monoUntil:0};
    const timeout = setTimeout(() => controller.abort(),3000);
    try {
      const response = await nativeFetch("/_nexpoly/status", {
        headers:{"X-Nexpoly-Page":page, "X-Nexpoly-Entry-Check":"1"},
        credentials:"same-origin", cache:"no-store", signal:controller.signal,
      });
      if (expired || entry !== attempt) return;
      if ([401,403].includes(response.status)) return expire();
      if (response.ok) {
        const grant = await response.json();
        if (expired || entry !== attempt) return;
        if (grant.authorized === false) return expire();
        if (grant.authorized === true && Number.isFinite(grant.valid_until_ms)) {
          attempt.until = Math.min(Date.now()+20000, grant.valid_until_ms);
          attempt.monoUntil = performance.now() + attempt.until - Date.now();
        }
      }
    } catch { /* Commit may retry a failed prepare exactly once. */ }
    finally { clearTimeout(timeout); }
    attempt.state = "ready";
    finishEntry(attempt);
  }
  const check = async () => {
    if (expired) return;
    const id = ++counter;
    try {
      const response = await nativeFetch("/_nexpoly/status", {
        headers: { "X-Nexpoly-Page": page, ...(freshEntry && { "X-Nexpoly-Entry-Check": "1" }) },
        cache: "no-store", credentials: "same-origin",
        signal: AbortSignal.timeout(3000),
      });
      if (expired || id !== counter) return;
      if ([401, 403].includes(response.status)) return expire();
      if (response.ok) {
        const grant = await response.json();
        if (expired || id !== counter) return;
        if (grant.authorized === true && Number.isFinite(grant.valid_until_ms)) {
          const remaining = grant.valid_until_ms - Date.now();
          if (remaining <= 0) return expire();
          deadline = performance.now() + Math.min(20000, remaining);
          arm();
          if (!document.hidden && !(entry?.commit && ["checking","ready"].includes(entry.state))) {
            document.documentElement.style.visibility = "";
            if (parentNonce && parentOrigin && parent !== window) {
              acknowledge(parentNonce, returnHome);
              returnHome = false;
              parentNonce = "";
              freshEntry = false;
            }
          }
        }
      }
    } catch { /* The last confirmed deadline remains in force. */ }
  };
  function conceal() {
    ++counter;
    if (entry?.state === "consumed") entry.focusUsed = true;
    if (entry && !["cancelled","consumed"].includes(entry.state)) discardEntry("stale");
    document.documentElement.style.visibility = "hidden";
  }
  window.addEventListener("message", event => {
    const data = event.data;
    if (expired || event.source !== parent || event.origin !== parentOrigin || data?.page_context !== page ||
        typeof data.nonce !== "string" || !data.nonce) return;
    if (phasedEntry) {
      if (data.type === "nexpoly:openscience:focus-editor") {
        if (document.hidden || location.pathname !== "/" || entry?.nonce !== data.nonce || entry.state !== "consumed" ||
            !entry.home || entry.focusUsed || performance.now() >= entry.monoUntil || Date.now() >= entry.until) return;
        entry.focusUsed = true;
        const editor = document.querySelector('[data-component="prompt-input"][role="textbox"][contenteditable="true"]');
        if (!editor || (document.activeElement && document.activeElement !== document.body && document.activeElement !== editor) ||
            editor.closest('[hidden],[inert],[aria-disabled="true"]') ||
            Array.from(document.querySelectorAll('dialog[open],[role="dialog"]')).some(d => d.getClientRects().length)) return;
        const rect = editor.getBoundingClientRect();
        if (rect.width && rect.height && editor.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2))) {
          editor.focus({preventScroll:true});
        }
        return;
      }
      if (data.type === "nexpoly:openscience:cancel-entry") {
        retireEntry(data.nonce);
        if (entry?.nonce === data.nonce) discardEntry("cancelled");
        return;
      }
      if (data.type === "nexpoly:openscience:prepare-entry") {
        if (!document.hidden && !retiredEntries.has(data.nonce) && entry?.nonce !== data.nonce) void startEntry(data.nonce, false, false);
        return;
      }
      if (data.type === "nexpoly:openscience:commit-entry") {
        if (document.hidden || retiredEntries.has(data.nonce)) return;
        if (entry?.nonce !== data.nonce || entry.state === "stale") {
          void startEntry(data.nonce, true, data.returnHome === true);
        } else if (entry.nonce === data.nonce && ["checking","ready"].includes(entry.state)) {
          entry.commit = true;
          entry.home = data.returnHome === true;
          finishEntry(entry);
        }
        return;
      }
    }
    if (data.type !== "nexpoly:openscience:recheck") return;
    discardEntry("cancelled");
    parentNonce = data.nonce;
    freshEntry = data.freshAuthorization === true;
    returnHome = data.returnHome === true;
    void check();
  });
  window.addEventListener("pagehide", conceal);
  window.addEventListener("pageshow", event => { if (event.persisted) void check(); });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) conceal();
    else void check();
  });
  window.addEventListener("focus", check);
  arm();
  setInterval(check, 4000);
  void check();
})();
