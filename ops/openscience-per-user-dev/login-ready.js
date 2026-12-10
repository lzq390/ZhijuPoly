// The parent asks after checking the current page's authority.
;(() => {
  const page = history.state?.npPage, origin = history.state?.npParent;
  if (!page || !origin || parent === window) return;

  let activeNonce, controller;
  addEventListener("message", async event => {
    const data = event.data;
    if (event.source !== parent || event.origin !== origin || data?.type !== "nexpoly:openscience:prepare-login" ||
        data.page_context !== page || typeof data.nonce !== "string" || !data.nonce || data.nonce === activeNonce) return;
    const nonce = activeNonce = data.nonce;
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
      const response = await fetch(url, {signal, cache:"no-store", redirect:"error"});
      if (!response.ok || !Array.isArray(await response.json())) throw Error("Workspace history unavailable");
      // The UI can replace the editor during its first session read. Check the live DOM after the read.
      await new Promise((resolve, reject) => {
        signal.throwIfAborted();
        const check = () => {
          const inputs = document.querySelectorAll('[data-component="prompt-input"][role="textbox"]');
          if (Array.from(inputs).some(input => input.isContentEditable &&
              !input.closest('[aria-disabled="true"],[hidden],[inert]'))) resolve();
        };
        observer = new MutationObserver(check);
        observer.observe(document, {subtree:true, childList:true, attributes:true,
          attributeFilter:["contenteditable","aria-disabled","hidden","inert","role","data-component"]});
        signal.addEventListener("abort", () => reject(Error("Workspace preparation cancelled")), {once:true});
        check();
      });
      if (!signal.aborted) send("nexpoly:openscience:login-prepared");
    } catch {
      send("nexpoly:openscience:login-unavailable");
    } finally {
      clearTimeout(timer);
      observer?.disconnect();
    }
  });
})();
