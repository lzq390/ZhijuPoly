// Adapt only the entry actually referenced by the reviewed November UI index.
import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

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

// Only the same-origin development profile mounts this immutable UI below
// /assistant/. Keep the SDK's logical routes intact for snapshots, chat
// navigation and deep links. m2-browser scopes history writes in the frame.
export async function installDev9001HttpUi(uiRoot, assets, app) {
  function replaceOnce(before, after) {
    if (app.split(before).length !== 2) throw Error("Unexpected HTTP workspace bootstrap");
    app = app.replace(before, () => after);
  }
  replaceOnce('gw=function(e){return"/"+e}', 'gw=function(e){return"/assistant/"+e}');
  replaceOnce('location.pathname === "/"', 'location.pathname === "/assistant/"');
  const logicalPath = 'window.location.pathname.slice("/assistant".length)';
  replaceOnce("window.location.pathname.replace(", logicalPath + ".replace(");
  replaceOnce("As(window.location.pathname,jn())", "As(" + logicalPath + ",jn())");
  // Set the base before the SDK builds its Request (including POST bodies).
  replaceOnce("}/openscience-api`", "}/assistant/openscience-api`");

  // Dynamic module imports are relative. These fixed chunks also carry
  // absolute font, sprite, WASM, worker and editor-control module URLs.
  const scoped = source => source.replaceAll("/assets/", "/assistant/assets/").replaceAll("/fonts/", "/assistant/fonts/");
  const chunks = [
    "index-CLG89VVQ.css", "katex-DvXFAOB1.css", "katex-Cp579UoJ.css",
    "RDKit_minimal-cV1tAl2p.js", "pdf.worker.min-BUZPQQf9.js", "session-DxSaVjPe.js",
  ];
  for (const file of chunks) {
    const path = "/assets/" + file;
    // Apply this last, preserving the verified M4 and quota editor patches.
    const source = (assets.get(path) ?? await readFile(join(uiRoot, path))).toString("utf8");
    const updated = scoped(source);
    if (updated === source) throw Error("Unexpected HTTP workspace asset");
    assets.set(path, updated);
  }
  return scoped(app);
}
