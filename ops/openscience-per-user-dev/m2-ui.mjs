// Adapt only the entry actually referenced by the reviewed November UI index.
import { createHash } from "node:crypto";

const entry = "/assets/index-production-52b20bca83f6.js";
const digest = "52b20bca83f65772bb46e040d7252873ed90115c2910402abd11ed49d135a2f4";
const anchor = 'const trustedParent=XA(document.referrer);return trustedParent&&["http://114.214.255.154:9000","http://114.214.255.154:9001"].includes(trustedParent)';

// The pinned SDK's be(directory) loads real sessions into the same Solid store
// the sidebar subscribes to. It already shares an outstanding load per directory.
function prioritizeFirstList(source) {
  function replaceOnce(before, after) {
    if (source.split(before).length !== 2) throw Error("Unexpected general session bootstrap");
    source = source.replace(before, () => after);
  }
  replaceOnce("function b8(){", `function b8(){
    let firstGeneralList;
    function afterFirstList(directory, read) {
      return firstGeneralList && directory === jn() ? firstGeneralList.then(read) : read();
    }
  `);
  const storeReady = "return{data:h,set:f,get ready(){return h.ready}";
  replaceOnce(storeReady, `
    if (location.pathname === "/" && history.state?.npPage && Ll(null, parent !== window)) {
      const directory = jn();
      const [,setStore] = fe(directory,{bootstrap:false});
      setStore("limit", value => Math.max(value,cP));
      // A slow session backend must not indefinitely delay other controls.
      firstGeneralList = new Promise(resolve => {
        function release() {
          clearTimeout(timer);
          firstGeneralList = undefined;
          resolve();
        }
        const timer = setTimeout(release, 200);
        be(directory).then(release, release);
      });
    }
  ` + storeReady);
  // Defer auxiliary lookups only while that initial list is outstanding.
  // Permissions, questions, session status and the editor's primary bootstrap
  // keep their original scheduling. Subsequent calls see no extra wait.
  for (const call of ["U.command.list()", "U.app.skills()", "U.mcp.status()", "U.lsp.status()", "U.vcs.get()"]) {
    replaceOnce(call + ".then", "afterFirstList(F,()=>" + call + ").then");
  }
  return source;
}

export function patchUiAsset(pathname, originalText, parentOrigins, prioritizeSessions = false) {
  if (pathname !== entry && "/" + pathname !== entry) return originalText;
  if (createHash("sha256").update(originalText).digest("hex") !== digest ||
      originalText.split(anchor).length !== 2) throw Error("Unexpected OpenScience UI build");
  if (!Array.isArray(parentOrigins) || !parentOrigins.length ||
      !parentOrigins.every(origin => new URL(origin).origin === origin && /^https?:/.test(origin))) {
    throw Error("Explicit trusted parent origins required");
  }
  const source = originalText.replace(anchor, "const trustedParent=XA(history.state?.npParent || document.referrer);return trustedParent&&" +
    JSON.stringify(parentOrigins) + ".includes(trustedParent)");
  return prioritizeSessions ? prioritizeFirstList(source) : source;
}
