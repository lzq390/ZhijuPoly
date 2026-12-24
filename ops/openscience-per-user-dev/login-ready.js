// The parent asks after checking the current page's authority.
;(() => {
  const page = history.state?.npPage, origin = history.state?.npParent;
  if (!page || !origin || parent === window) return;
  const stamp = () => window.performance.timeOrigin + window.performance.now();

  let activeNonce, controller;
  addEventListener("message", async event => {
    const data = event.data;
    if (event.source !== parent || event.origin !== origin || data?.type !== "nexpoly:openscience:prepare-login" ||
        data.page_context !== page || typeof data.nonce !== "string" || !data.nonce || data.nonce === activeNonce) return;
    const nonce = activeNonce = data.nonce;
    const timing = {prepare:stamp()};
    window.__npLoginTiming = undefined;
    controller?.abort();
    const current = controller = new AbortController();
    const {signal} = current;
    const timer = setTimeout(() => current.abort(), 60000);
    const send = type => {
      if (activeNonce === nonce && history.state?.npPage === page) parent.postMessage({type, page_context:page, nonce}, origin);
    };
    let observer;
    try {
      const url = new URL("/openscience-api/session", location.origin);
      url.searchParams.set("directory", "/openscience/files/general");
      // The native sidebar can read this same directory in parallel. Mark
      // only this request; the router does not use or forward the marker.
      timing.fetch = stamp();
      const response = await fetch(url, {signal, cache:"no-store", redirect:"error", priority:"high",
        headers:{"X-Nexpoly-Login-History":"1"}});
      timing.headers = stamp();
      if (!response.ok || !Array.isArray(await response.json())) throw Error("Workspace history unavailable");
      timing.history = stamp();
      // The UI can replace the editor during its first session read. Check the live DOM after the read.
      await new Promise((resolve, reject) => {
        signal.throwIfAborted();
        const check = () => {
          const inputs = document.querySelectorAll('[data-component="prompt-input"][role="textbox"]');
          if (Array.from(inputs).some(input => input.isContentEditable &&
              !input.closest('[aria-disabled="true"],[hidden],[inert]'))) {
            timing.editor = stamp();
            observer?.disconnect();
            resolve();
            return true;
          }
          return false;
        };
        if (check()) return;
        observer = new MutationObserver(check);
        observer.observe(document, {subtree:true, childList:true, attributes:true,
          attributeFilter:["contenteditable","aria-disabled","hidden","inert","role","data-component"]});
        signal.addEventListener("abort", () => reject(Error("Workspace preparation cancelled")), {once:true});
      });
      if (!signal.aborted && activeNonce === nonce && history.state?.npPage === page) {
        // Anonymous local timings only. Never put the page, nonce, user
        // or timings in storage, or add fields to the login message.
        timing.posted = stamp();
        window.__npLoginTiming = timing;
        send("nexpoly:openscience:login-prepared");
      }
    } catch {
      send("nexpoly:openscience:login-unavailable");
    } finally {
      clearTimeout(timer);
      observer?.disconnect();
    }
  });
})();
