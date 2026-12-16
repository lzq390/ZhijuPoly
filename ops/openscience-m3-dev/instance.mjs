// Only the trusted router supplies the handle. It never enters message parts, model input or MCP arguments.
import { rememberPreparation } from "./draft-history.mjs";
import { AsyncLocalStorage } from "node:async_hooks";
import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";

const requests = new AsyncLocalStorage();
const forms = new AsyncLocalStorage();
const turns = new Map();
// Keys are live processor objects. Conversation history and client-supplied
// message parts never populate this map.
const predictionReplies = new WeakMap();
const predict = "predict_polymer_properties";
const twoPlaces = new Intl.NumberFormat("en-US", {
  useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 2,
});
const ttl = 15 * 60_000;
export const withToolTurn = (c, next) =>
  forms.run(c.req.header("x-nexpoly-form-action"), () =>
    requests.run(c.req.header("x-nexpoly-tool-turn"), next),
  );

export function rememberTurn(session, message) {
  const handle = requests.getStore();
  if (!handle) return;
  const now = Date.now();
  for (const [key, entry] of turns) if (entry.until <= now) turns.delete(key);
  turns.set(session + "/" + message, { handle, until: now + ttl });
}

function predictionReply(args, result) {
  if (result.isError || !Array.isArray(args.properties) || !args.properties.length) return;
  let data = result.structuredContent;
  if (!data && result.content?.length === 1 && result.content[0].type === "text") {
    try { data = JSON.parse(result.content[0].text); } catch { return; }
  }
  if (!data?.predictions || !data.units) return;
  const lines = [];
  for (const property of new Set(args.properties)) {
    if (typeof property !== "string" || !property || !Object.hasOwn(data.predictions, property) ||
        !Number.isFinite(data.predictions[property]) || !Object.hasOwn(data.units, property) ||
        typeof data.units[property] !== "string") return;
    const value = twoPlaces.format(data.predictions[property]), unit = data.units[property];
    lines.push(`The predicted ${property} is ${value}${unit ? " " + unit : ""}.`);
  }
  return { text: lines.join("\n\n"), data };
}

function brokenPredictionText(text, finish) {
  // The pinned Qwen model can echo the tool wire format until its token limit.
  // Preserve normal explanations, conversions, and model-generated prose.
  if (finish === "length") {
    return /<\/?tool_(?:call|response)>|\{\s*"(?:name"\s*:\s*"capability_gateway_predict_polymer_properties|predictions"\s*:)/u.test(text);
  }
  if (finish !== "stop") return false;
  const body = text.trim();
  if (/^<tool_(?:call|response)>[\s\S]*<\/tool_(?:call|response)>$/u.test(body)) return true;
  try {
    const wire = JSON.parse(body);
    return wire?.name === "capability_gateway_" + predict || !!(wire?.predictions && wire.units);
  } catch { return false; }
}

// The prompt loop gives each active session/turn its own closure. Only the
// immediate next model step can use a successful call from the same user turn.
export function createPredictionRecovery() {
  let previous;
  function matches(pending, message, previousMessageID) {
    return pending && pending.message.id === previousMessageID && pending.message.sessionID === message.sessionID &&
      pending.message.parentID === message.parentID && pending.message.providerID === message.providerID &&
      pending.message.modelID === message.modelID;
  }
  const recover = async (processor, previousMessageID, getParts, writePart, writeMessage) => {
    const message = processor.message, pending = previous;
    previous = undefined;
    const saved = predictionReplies.get(processor);
    predictionReplies.delete(processor);
    if (message.error || !["m4local", "m4local-responses"].includes(message.providerID)) return;
    if (saved && message.finish === "tool-calls") {
      const parts = await getParts(message.id);
      const tools = parts.filter(p => p.type === "tool");
      if (tools.length === 1 && tools[0].tool === "capability_gateway_" + predict &&
          tools[0].state.status === "completed" && tools[0].callID === saved.call) {
        previous = { ...saved, message };
      }
      return;
    }
    if (!matches(pending, message, previousMessageID) || !["stop", "length"].includes(message.finish)) return;
    const parts = await getParts(message.id);
    if (parts.some(p => p.type === "tool")) return;
    const texts = parts.filter(p => p.type === "text" && !p.synthetic && !p.ignored);
    if (texts.length !== 1 || !brokenPredictionText(texts[0].text, message.finish)) return;
    // updatePart publishes the canonical replacement to the open tab as well
    // as durable history. Keep the native step-finish and its actual token usage.
    await writePart({ ...texts[0], text: pending.text });
    message.finish = "stop";
    await writeMessage(message);
  };
  recover.onError = async (message, previousMessageID, error, abort, getParts, writePart, newPartID) => {
    const pending = previous;
    const failure = error?.data;
    const request = failure?.responseHeaders?.["x-nexpoly-unconfirmed-model-request"];
    if (!matches(pending, message, previousMessageID) || abort.aborted || message.error || message.finish ||
        error?.name !== "APIError" || failure?.statusCode !== 422 || failure.isRetryable !== false ||
        !/^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/u.test(request ?? "")) return false;
    let detail;
    try { detail = JSON.parse(failure.responseBody).detail; } catch { return false; }
    if (detail !== "Provider dispatch is unconfirmed; automatic retry is disabled") return false;

    // Re-read the durable native part. Only the authenticated call observed by
    // this live prompt loop can establish a fallback for its immediate successor.
    const tools = (await getParts(previousMessageID)).filter(p => p.type === "tool");
    const part = tools[0];
    if (tools.length !== 1 || part.tool !== "capability_gateway_" + predict || part.callID !== pending.call ||
        part.sessionID !== message.sessionID || part.messageID !== previousMessageID ||
        part.state?.status !== "completed" || !isDeepStrictEqual(part.state.input, pending.args)) return false;
    let data;
    try { data = JSON.parse(part.state.output); } catch { return false; }
    if (!isDeepStrictEqual(data, pending.data)) return false;
    const parts = await getParts(message.id);
    if (parts.some(p => p.type !== "step-start") || abort.aborted) return false;

    previous = undefined;
    await writePart({ type: "text", id: newPartID(), sessionID: message.sessionID, messageID: message.id,
      text: pending.text, metadata: { nexpolyPredictionRecovery: {
        source: "saved_native_prediction", callID: part.callID, toolMessageID: previousMessageID,
        reason: "upstream_unavailable", modelRequestID: request,
      } } });
    message.finish = "stop";
    return true;
  };
  return recover;
}

export async function toolsForTurn(input, jsonSchema, predictionCard = false) {
  const session = input.session.id,
    turn = input.processor.message.parentID;
  const entry = turns.get(session + "/" + turn);
  if (!entry || entry.until <= Date.now()) return {};
  async function rpc(path, body) {
    const r = await fetch("http://localhost/" + path, {
      unix: "/m3-peer/tools.sock",
      method: "POST",
      headers: { "content-type": "application/json", authorization: "Bearer " + entry.handle },
      body: JSON.stringify({ session, turn, ...body }),
      signal: AbortSignal.timeout(55000),
    });
    if (!r.ok) throw Error("OpenScience tool authorization or service unavailable (" + r.status + ")");
    return r.json();
  }
  const catalog = await rpc("catalog", {});
  const tools = {};
  for (const definition of catalog.tools) {
    const name = definition.name,
      key =
        (["kb_search", "kb_read_citation"].includes(name) ? "knowledge_service_" : "capability_gateway_") +
        name;
    tools[key] = {
      type: "dynamic",
      description: definition.description,
      inputSchema: jsonSchema(definition.inputSchema),
      execute: async (args, opts) => {
        const result = await rpc("call", { call: opts.toolCallId, tool: name, arguments: args });
        await rememberPreparation(name, result.structuredContent, session, input.processor.message.id, opts.toolCallId);
        if (name === predict && ["m4local", "m4local-responses"].includes(input.processor.message.providerID)) {
          const reply = predictionReply(args, result);
          if (reply) predictionReplies.set(input.processor, { ...reply, call: opts.toolCallId, args });
          // The native tool wrapper persists metadata separately from output
          // and model content. Only an authenticated, successful Tg call can
          // mark a completed part for display while the next step streams.
          const tg = "Glass transition temperature";
          if (predictionCard && reply && args.properties.length === 1 && args.properties[0] === tg &&
              reply.data.units[tg] === "°C" && typeof args.smiles === "string" && args.smiles.trim()) {
            result.metadata = { ...result.metadata, nexpolyTg: {
              session, turn, message: input.processor.message.id, call: opts.toolCallId,
              smiles: args.smiles, celsius: reply.data.predictions[tg],
            } };
          }
        }
        return result;
      },
      // Prepare authorization before the native permission prompt. The router reads the
      // actual pending permission back from this instance when the browser answers it.
      prepare: (args, opts) => rpc("prepare", { call: opts.toolCallId, tool: name, arguments: args }),
    };
  }
  return tools;
}

// The instance can redeem this short-lived handle only for the action that the browser already requested.
export async function formTool(name, args) {
  const handle = forms.getStore();
  if (!handle) throw Error("Missing authenticated form context");
  const r = await fetch("http://localhost/form", {
    unix: "/m3-peer/tools.sock",
    method: "POST",
    headers: { authorization: "Bearer " + handle, "content-type": "application/json" },
    body: JSON.stringify({ tool: name, arguments: args }),
    signal: AbortSignal.timeout(28000),
  });
  if (!r.ok) throw Error("Development form transport unavailable");
  return r.json();
}

function currentTurn(session, message) {
  const entry = turns.get(session + "/" + message);
  if (!entry || entry.until <= Date.now()) throw Error("A current workspace turn is required");
  return entry;
}

// Only the pinned message-summary hook calls this. The session title and
// foreground/tool steps have different inputs and must keep independent calls.
export async function messageTitle(session, message, generate) {
  const entry = currentTurn(session, message);
  const handle = requests.getStore();
  if (handle && handle !== entry.handle) throw Error("Workspace turn changed");
  if (!entry.summaryTitle) {
    // Remember failures too. A later processor step must not resubmit a
    // potentially paid request. The provider handles its own safe retries.
    entry.summaryTitle = Promise.resolve().then(generate);
  } else {
    console.info(JSON.stringify({
      event: "m4_message_title_join",
      session: createHash("sha256").update(session).digest("hex").slice(0, 16),
    }));
  }
  const title = await entry.summaryTitle;
  if (entry !== currentTurn(session, message)) throw Error("Workspace turn changed");
  return title;
}

export function modelHeaders(session, message, background = false) {
  const entry = currentTurn(session, message);
  return {
    "x-m4-handle": entry.handle,
    "x-m4-session": session,
    "x-m4-turn": message,
    ...(background && {"x-m4-background": "1"}),
    "x-m4-request": crypto.randomUUID(),
  };
}

// Send only to the workspace's private peer. SDK retries carry the same request ID.
export function modelFetch(input, init) {
  const url = new URL(input instanceof Request ? input.url : input);
  const headers = new Headers(init?.headers);
  const turn = headers.get("x-m4-handle");
  if (
    url.origin !== "http://m4-model.invalid" ||
    !["/v1/chat/completions", "/v1/responses"].includes(url.pathname) ||
    init?.method !== "POST" ||
    !turn
  )
    throw Error("Unsupported workspace model destination");
  headers.delete("x-m4-handle");
  headers.set("authorization", "Bearer " + turn);
  return fetch("http://localhost" + url.pathname, {
    ...init,
    headers,
    unix: "/m3-peer/tools.sock",
    redirect: "error",
  });
}
