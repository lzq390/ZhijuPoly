// Record only control labels and bounded, sanitized request metadata. Conversation bodies stay private.
const chatPath = path => path.replace(/\b(?:ses|msg|prt)_[\w-]+\b/g, ":id");
const endpoints = new Set(["/provider", "/config", "/config/providers", "/agent", "/global/health", "/session",
  "/session/:id/message", "/session/:id/prompt_async", "/api/resolve-folder/validate"]);
export function isSingleTestPrompt(body, prompt, modelID) {
  if (!body || !Array.isArray(body.parts) || body.parts.length !== 1 || body.system !== undefined ||
      body.model?.modelID !== modelID || !["m4local", "m4local-responses"].includes(body.model.providerID)) return false;
  const [part] = body.parts;
  return part?.type === "text" && part.text === prompt &&
    Object.keys(part).every(key => ["type", "text", "id"].includes(key)) &&
    (part.id === undefined || (typeof part.id === "string" && /^prt_[a-zA-Z0-9_-]+$/.test(part.id)));
}

export function observeChat(page, agent) {
  const events = [];
  const keep = entry => {
    events.push(entry);
    if (events.length > 100) events.shift();
  };
  page.on("response", response => {
    const url = new URL(response.url());
    if (url.origin !== agent || !url.pathname.startsWith("/openscience-api/")) return;
    const path = chatPath(url.pathname.slice("/openscience-api".length));
    const method = response.request().method();
    if (!endpoints.has(path) || (method === "GET" && path === "/session/:id/message")) return;
    const entry = { method, path, http: response.status() };
    keep(entry);
    if (response.status() >= 400) response.json().then(data => {
      const code = data?.error?.code ?? data?.error ?? data?.code;
      if (typeof code === "string" && /^[a-zA-Z0-9_:-]{1,100}$/.test(code)) entry.error = code;
    }).catch(() => {});
  });
  page.on("requestfailed", request => {
    const u = new URL(request.url());
    const path = chatPath(u.pathname.slice("/openscience-api".length));
    if (u.origin === agent && u.pathname.startsWith("/openscience-api/") && endpoints.has(path))
      keep({ method: request.method(), path, failed: /^net::ERR_[A-Z_]+$/.test(request.failure()?.errorText ?? "") ? request.failure().errorText : "request_failed" });
  });
  page.on("pageerror", error => keep({ page_error: error.name }));
  return events;
}

export async function composerState(frame) {
  return frame.evaluate(() => {
    const editor = document.querySelector('[data-component="prompt-input"]');
    const form = editor?.closest("form");
    const visible = node => node.getClientRects().length > 0 && getComputedStyle(node).visibility !== "hidden";
    const label = node => (node.getAttribute("aria-label") || node.title || node.textContent || "").trim().slice(0, 100);
    const errors = [...document.querySelectorAll('[role="alert"], [data-component="toast"], [data-sonner-toast], [data-slot*="toast-title"], [data-slot*="toast-description"]')];
    const knownErrors = [
      [/select an agent and model|选择.{0,8}(代理|智能体).{0,8}模型|选择.{0,8}模型.{0,8}(代理|智能体)/i, "model_agent_required"],
      [/failed to create session|创建会话失败/i, "session_creation_failed"],
      [/知识库绑定失败/i, "knowledge_binding_failed"],
      [/request failed|请求失败/i, "request_failed"],
    ];
    const messages = errors.filter(visible).map(node => {
      const text = label(node);
      return text && (knownErrors.find(([pattern]) => pattern.test(text))?.[1] ?? "other_visible_notice");
    }).filter(Boolean);
    return { editor: Boolean(editor), text_length: editor?.innerText.trim().length ?? 0,
      controls: form ? [...form.querySelectorAll('button, [role="combobox"]')].filter(visible)
        .map(node => ({ role: node.getAttribute("role"), type: node.getAttribute("type"), label: label(node), disabled: Boolean(node.disabled) })) : [],
      messages: [...new Set(messages)] };
  });
}

export async function waitForGeneralBridge(page, agent, selectedFrame = null) {
  // This is the same read-only snapshot exchange the parent uses on iframe load.
  await page.evaluate(({agent, selectedFrame}) => new Promise((resolve, reject) => {
    const iframe = selectedFrame ?? [...document.querySelectorAll("iframe")].find(f => new URL(f.src, location.href).origin === agent);
    if (!iframe?.contentWindow) return reject(Error("Workspace frame missing"));
    const request = () => iframe.contentWindow.postMessage({ namespace: "openscience.zhijupoly", version: 1,
      type: "general.sessions.request" }, agent);
    const stop = () => {
      clearInterval(timer);
      clearTimeout(deadline);
      window.removeEventListener("message", received);
    };
    const received = event => {
      if (event.source !== iframe.contentWindow || event.origin !== agent || event.data?.namespace !== "openscience.zhijupoly"
          || event.data?.version !== 1 || event.data?.type !== "general.sessions.snapshot") return;
      stop();
      resolve();
    };
    const timer = setInterval(request, 500);
    const deadline = setTimeout(() => { stop(); reject(Error("General-session sidebar bridge unavailable")); }, 30000);
    window.addEventListener("message", received);
    request();
  }), {agent, selectedFrame});
}

export async function newChatComposer(page, frame, agent, prefix = "") {
  // The sidebar's click handler returns before its bridge creates and navigates to the session.
  // A path-mounted assistant shares the portal origin with other frames.
  const selectedFrame = prefix ? await frame.frameElement() : null;
  try {
    await waitForGeneralBridge(page, agent, selectedFrame);
  } finally {
    await selectedFrame?.dispose();
  }
  const [created] = await Promise.all([
    page.waitForResponse(r => r.request().method() === "POST" && new URL(r.url()).origin === agent
      && new URL(r.url()).pathname === prefix + "/openscience-api/session"
      && (!prefix || (!r.request().serviceWorker() && r.request().frame() === frame)), { timeout: 40000 }),
    page.locator(".np-sidebar-desktop").getByRole("button", { name: "新建对话", exact: true }).click(),
  ]);
  if (!created.ok()) throw Error("Create general chat HTTP " + created.status());
  const { id } = await created.json();
  if (typeof id !== "string" || !/^ses_[A-Za-z0-9_-]+$/.test(id)) throw Error("Missing created chat identity");
  await frame.waitForFunction(path => location.pathname === path, prefix + "/chat/" + id, { timeout: 20000 });
  const editor = frame.locator('[data-component="prompt-input"][role="textbox"][contenteditable="true"]');
  await editor.waitFor({ state: "visible", timeout: 20000 });
  return { id, editor };
}

// Standalone so Playwright can execute the same selector inside the workspace frame.
export function firstVisibleFullReply({ids, normalized, samples = window.__npChatAction.bodies}) {
  return samples.find(sample => ids.includes(sample.id) && sample.normalized === normalized);
}
