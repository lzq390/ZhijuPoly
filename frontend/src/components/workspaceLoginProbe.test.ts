/* @vitest-environment jsdom */
import { expect, it, vi } from "vitest";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { runInNewContext } from "node:vm";

const probe = readFileSync(resolve(import.meta.dirname, "../../../ops/openscience-per-user-dev/login-ready.js"), "utf8");

it("waits for the current editor after session loading and cancels superseded reads", async () => {
  const frame = document.createElement("iframe");
  document.body.append(frame);
  const child = frame.contentWindow! as Window & typeof globalThis;
  const replies = vi.spyOn(window, "postMessage").mockImplementation(() => {});
  const release: Array<() => void> = [];
  const fetch = vi.fn((_url: URL, init: RequestInit) => new Promise(resolve => {
    init.signal?.addEventListener("abort", () => resolve({ok:false}), {once:true});
    release.push(() => resolve({ok:true, json: async () => []}));
  }));
  try {
    runInNewContext(probe, {window:child, parent:window, document:child.document, location,
      history:{state:{npPage:"page", npParent:location.origin}}, addEventListener:child.addEventListener.bind(child),
      URL, AbortController, setTimeout, clearTimeout, MutationObserver:child.MutationObserver, fetch});
    const editor = child.document.createElement("div");
    editor.setAttribute("data-component", "prompt-input");
    editor.setAttribute("role", "textbox");
    Object.defineProperty(editor, "isContentEditable", {value:true});
    child.document.body.append(editor);
    const ask = (nonce: string) => child.dispatchEvent(new child.MessageEvent("message", {
      origin:location.origin, source:window, data:{type:"nexpoly:openscience:prepare-login", page_context:"page", nonce}
    }));
    ask("previous");
    ask("latest");
    expect(fetch).toHaveBeenCalledTimes(2);
    expect(fetch.mock.calls[0][1].signal?.aborted).toBe(true);
    editor.hidden = true;
    release[1]();
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(replies).not.toHaveBeenCalled();
    editor.hidden = false;
    await vi.waitFor(() => expect(replies).toHaveBeenCalledExactlyOnceWith(
      {type:"nexpoly:openscience:login-prepared", page_context:"page", nonce:"latest"}, location.origin));
  } finally {
    replies.mockRestore();
    frame.remove();
  }
});
