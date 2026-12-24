// The private instance socket and the original authenticated page are both required.
import http from "node:http";
import { createHash, randomBytes, randomUUID } from "node:crypto";
import { chmod, readFile } from "node:fs/promises";
import { once } from "node:events";

import { connectAdapters, modelAdapter } from "./adapter-router.mjs";

const names = new Set([
  "predict_polymer_properties",
  "polymerize_monomers",
  "dft_job_submit",
  "dft_job_status",
  "dft_job_list",
  "dft_job_result",
]);
const predictionTool = "predict_polymer_properties";
const tg = "Glass transition temperature";
function isTgCall(data) {
  const args = data.arguments;
  return data.tool === predictionTool && args && Object.keys(args).length === 2 &&
    typeof args.smiles === "string" && args.smiles.trim() && args.smiles.length <= 4096 &&
    Array.isArray(args.properties) && args.properties.length === 1 && args.properties[0] === tg;
}
const sha = (value) => createHash("sha256").update(value).digest("hex");
const ordered = (value) =>
  Array.isArray(value)
    ? value.map(ordered)
    : value && typeof value === "object"
      ? Object.fromEntries(
          Object.keys(value)
            .sort()
            .map((k) => [k, ordered(value[k])]),
        )
      : value;
const deny = (status, message) => Object.assign(Error(message), { status });

// A slot covers the full dispatch, including final delivery authorization.
function candidatePredictionQueue(maxOwners, slots) {
  const owners = new Set(), waiting = [];
  let active = 0;
  return async (owner, signal, dispatch) => {
    if (signal.aborted) throw deny(409, "prediction_cancelled");
    if (owners.has(owner) || owners.size >= maxOwners) throw deny(429, "prediction_capacity");
    owners.add(owner);
    let acquired = false;
    try {
      await new Promise((resolve, reject) => {
        let timer;
        function enter() {
          clearTimeout(timer);
          signal.removeEventListener("abort", cancelled);
          acquired = true;
          active++;
          resolve();
        }
        function remove(error) {
          const index = waiting.indexOf(enter);
          if (index < 0) return;
          waiting.splice(index, 1);
          clearTimeout(timer);
          signal.removeEventListener("abort", cancelled);
          reject(error);
        }
        const cancelled = () => remove(deny(409, "prediction_cancelled"));
        if (active < slots) return enter();
        waiting.push(enter);
        signal.addEventListener("abort", cancelled, { once: true });
        timer = setTimeout(() => remove(deny(429, "prediction_queue_timeout")), 20_000);
      });
      return await dispatch();
    } finally {
      owners.delete(owner);
      if (acquired) {
        active--;
        waiting.shift()?.();
      }
    }
  };
}
async function bytes(stream, limit) {
  const parts = [];
  let count = 0;
  for await (const b of stream) {
    if ((count += b.length) > limit) throw deny(413, "payload_limit");
    parts.push(b);
  }
  return Buffer.concat(parts);
}
async function unix(socketPath, method, path, headers, payload, shutdown) {
  const timeout = AbortSignal.timeout(48000);
  const req = http.request({
    socketPath,
    method,
    path,
    headers,
    agent: false,
    signal: shutdown ? AbortSignal.any([shutdown, timeout]) : timeout,
  });
  req.on("error", () => {}); // once or the response iterator observes aborts during shutdown.
  const response = once(req, "response");
  req.end(payload);
  const [r] = await response,
    raw = await bytes(r, 2 * 1024 * 1024);
  if (r.statusCode !== 200)
    throw deny(r.statusCode >= 400 && r.statusCode < 500 ? r.statusCode : 503, "tool_upstream_refused");
  return JSON.parse(raw);
}
export async function toolRouter(config, auth, validate, services = null, {
  capacityFive = false, predictionOwners = capacityFive ? 5 : 0, predictionSlots,
} = {}) {
  const isolated = config.isolated_tg === true;
  const mixed = config.mixed_gate === true;
  if (process.env.NEXPOLY_DEV9001_RUNTIME === "1" && (!mixed || predictionSlots !== 8 ||
      config.gateway_socket !== "/run/dev9001/assistant/gateway/gateway.sock"))
    throw Error("The 9001 tool router requires the private shared RF gateway");
  if (mixed && (!isolated || predictionOwners !== 20))
    throw Error("Mixed RF admission requires the offline twenty-owner profile");
  if (isolated && (!services || config.adapters || !config.gateway_socket?.startsWith("/") || !config.ingressCredential ||
      !config.peer_sockets || !Object.values(config.peer_sockets).every(p => p.startsWith("/")) ||
      ![2, 20].includes(predictionOwners) || predictionOwners !== Object.keys(config.peer_sockets).length))
    throw Error("Invalid isolated Tg gateway");
  if (!isolated && ![0, 5, 10, 20].includes(predictionOwners)) throw Error("Invalid prediction capacity");
  if (predictionSlots !== undefined && (predictionOwners !== 20 || !config.gateway_socket ||
      !Number.isInteger(predictionSlots) || predictionSlots < 2 || predictionSlots > 8))
    throw Error("Invalid twenty-owner RF slots");
  const slots = predictionSlots ?? 2;
  const ingress = isolated ? config.ingressCredential :
    config.gateway_socket ? (await readFile(config.ingress_file, "utf8")).trim() : null;
  const adapters = config.adapters ? await connectAdapters(config.adapters, unix) : null;
  const turns = new Map(),
    approvals = new Map(),
    servers = [];
  const shutdown = new AbortController();
  let draining = false;
  function drain() {
    if (draining) return;
    draining = true;
    // Node removes its own Unix listeners. Never unlink a pre-existing path.
    for (const server of servers) server.close();
  }
  // Mixed requests share one FIFO with the portal, after native authentication.
  // Keep turn cancellation and single-call checks, without a second queue.
  const schedulePrediction = mixed ? (_owner, _signal, dispatch) => dispatch()
    : predictionOwners ? candidatePredictionQueue(predictionOwners, slots) : null;
  const gc = () => {
    for (const [k, t] of turns)
      if (t.until <= Date.now()) {
        turns.delete(k);
        for (const op of t.calls.values()) approvals.delete(op.id);
      }
  };
  async function mcp(method, params, credential) {
    const msg = await unix(
      config.gateway_socket,
      "POST",
      "/mcp",
      {
        authorization: "Bearer " + ingress,
        "content-type": "application/json",
        accept: "application/json, text/event-stream",
        ...(credential ? { "x-openscience-operation": credential } : {}),
      },
      JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }),
      shutdown.signal,
    );
    if (!msg.result || msg.error) throw deny(502, "tool_protocol_failed");
    return msg.result;
  }
  function begin(page, session, credential, browserResponse) {
    gc();
    const handle = randomBytes(32).toString("base64url");
    const prediction = schedulePrediction ? new AbortController() : null;
    if (prediction && browserResponse) {
      // A successful prompt_async response ends normally while its turn
      // continues. An abandoned browser request cancels the pending dispatch.
      const closed = () => { if (!browserResponse.writableFinished) prediction.abort(); };
      browserResponse.once("close", closed);
      if (browserResponse.destroyed) closed();
    }
    turns.set(handle, {
      page,
      session,
      prediction,
      credential: sha(credential),
      until: Date.now() + 15 * 60_000,
      calls: new Map(),
    });
    return handle;
  }
  function cancelPredictions(page, session, forwardingAbort = false) {
    if (!schedulePrediction) return;
    const delivery = isolated && forwardingAbort ? Promise.withResolvers() : null;
    for (const t of turns.values()) {
      if (t.page.owner === page.owner && t.session === session && (!isolated || t.page.login === page.login)) {
        if (delivery) t.abortDelivery ??= delivery.promise;
        t.prediction.abort();
      }
    }
    if (delivery) {
      // Never hold a response indefinitely if the instance itself is unavailable.
      const timer = setTimeout(delivery.resolve, 2000).unref();
      return () => {
        clearTimeout(timer);
        delivery.resolve();
      };
    }
  }
  async function original(t) {
    if (!t || t.until <= Date.now()) throw deny(401, "turn_expired");
    if (isolated && t.prediction.signal.aborted) throw deny(409, "turn_cancelled");
    await validate(t.page);
    const current = (await readFile(t.page.route.tokenFile, "utf8")).trim();
    if (sha(current) !== t.credential) throw deny(401, "workspace_generation_changed");
    if (t.until <= Date.now()) throw deny(401, "turn_expired");
    if (isolated && t.prediction.signal.aborted) throw deny(409, "turn_cancelled");
  }
  async function handle(user, req, res) {
    if (draining) throw deny(503, "tool_unavailable");
    gc();
    if (req.method !== "POST") throw deny(405, "method");
    const h = req.headers.authorization,
      t = typeof h === "string" && h.startsWith("Bearer ") && turns.get(h.slice(7));
    if (!t || t.page.owner !== user) throw deny(401, "workspace_turn_required");
    await original(t);
    if (services && req.url.startsWith("/v1/")) {
      try {
        return await services.model(req, res, t, bytes);
      } catch (error) {
        // services.model has already released any queue place. A queued
        // cancellation must not preempt the workspace's native abort signal
        // with a transport error. Never alter a response already in flight.
        if (isolated && t.abortDelivery && !res.headersSent && !res.destroyed) await t.abortDelivery;
        throw error;
      }
    }
    const data = JSON.parse(await bytes(req, 16384));
    if (req.url === "/form") {
      const form = t.form;
      if (
        !adapters ||
        !form ||
        data.tool !== form.tool ||
        JSON.stringify(ordered(data.arguments)) !== JSON.stringify(ordered(form.args))
      )
        throw deny(403, "form_action_mismatch");
      return adapterCall(t, form, "ui");
    }
    if (t.form) throw deny(403, "form_audience_mismatch");
    if (
      data.session !== t.session ||
      !/^msg_[a-zA-Z0-9_-]{1,120}$/.test(data.turn) ||
      (t.message && t.message !== data.turn)
    )
      throw deny(403, "turn_mismatch");
    t.message = data.turn;
    if (req.url === "/catalog") {
      const result = ingress ? await mcp("tools/list", {}) : { tools: [] };
      if (
        ingress &&
        (result.tools?.length !== names.size ||
          new Set(result.tools.map((x) => x.name)).size !== names.size ||
          result.tools.some((x) => !names.has(x.name)))
      )
        throw deny(502, "unexpected_tool_catalog");
      if (isolated) {
        await original(t);
        return { tools: result.tools.filter(x => x.name === predictionTool) };
      }
      if (adapters) result.tools.push(...(await adapters.catalog()));
      if (services) {
        const kb = await services.knowledge(t, "tools/list", {});
        result.tools.push(...kb.tools.filter((x) => ["kb_search", "kb_read_citation"].includes(x.name)));
      }
      return result;
    }
    if (isolated && (req.url !== "/call" || !isTgCall(data))) throw deny(403, "only_tg_allowed");
    if (services && req.url === "/call" && ["kb_search", "kb_read_citation"].includes(data.tool)) {
      const result = await services.knowledge(t, "tools/call", {
        name: data.tool,
        arguments: data.arguments,
      });
      await original(t);
      return result;
    }
    if (
      !["/prepare", "/call"].includes(req.url) ||
      (!(ingress && names.has(data.tool)) && !(adapters && modelAdapter(data.tool))) ||
      !/^[A-Za-z0-9_-]{1,128}$/.test(data.call) ||
      !data.arguments ||
      Array.isArray(data.arguments) ||
      typeof data.arguments !== "object"
    )
      throw deny(400, "invalid_tool_call");
    const hash = sha(JSON.stringify(ordered(data.arguments)));
    let op = t.calls.get(data.call);
    if (op && (op.hash !== hash || op.tool !== data.tool)) throw deny(409, "tool_call_changed");
    if (!op) {
      if (isolated && t.calls.size) throw deny(409, "only_one_prediction_per_turn");
      op = { id: randomUUID(), tool: data.tool, hash, turn: t, call: data.call, confirmed: false };
      t.calls.set(data.call, op);
      if (data.tool === "dft_job_submit") approvals.set(op.id, op);
    }
    const adapter = adapters && modelAdapter(data.tool);
    if (adapter) {
      if (req.url !== "/call") throw deny(403, "model_cannot_confirm");
      if (data.arguments.conversation_id !== undefined && data.arguments.conversation_id !== t.session)
        throw deny(403, "conversation_mismatch");
      return adapterCall(
        t,
        { name: adapter, tool: data.tool, args: data.arguments, turn: data.turn, call: data.call, id: op.id },
        "model",
      );
    }
    if (req.url === "/prepare") return { operation_id: op.id };
    if (data.tool === "dft_job_submit" && !op.confirmed) throw deny(403, "human_confirmation_required");
    if (schedulePrediction && data.tool === "predict_polymer_properties") {
      const controller = new AbortController();
      const signal = AbortSignal.any([controller.signal, t.prediction.signal]);
      // Leaving the browser closes page access but preserves accepted work.
      // A lost workspace /call socket must also cancel a pending native ticket.
      const dropped = mixed ? new AbortController() : null;
      const nativeAbort = mixed ? AbortSignal.any([dropped.signal, t.prediction.signal]) : null;
      const cancel = () => {
        if (!res.writableFinished && !t.page.clientClosed) dropped?.abort();
        controller.abort();
      };
      res.once("close", cancel);
      t.page.active.add(controller);
      function connected() {
        if (signal.aborted || res.destroyed || t.page.clientClosed) throw deny(409, "prediction_cancelled");
      }
      // Match the native operation by fingerprint, without logging the identity,
      // workspace, material, model output or any delegation credentials.
      const timing = predictionOwners === 20 || isolated ? {arrived: performance.now()} : null;
      let status = 200;
      try {
        connected();
        return await schedulePrediction(user, signal, async () => {
          if (timing) timing.acquired = performance.now();
          await original(t);
          connected();
          if (op.dispatched) throw deny(409, "prediction_already_dispatched");
          op.dispatched = true;
          return nativeCall(t, op, data, hash, connected, timing, nativeAbort);
        });
      } catch (error) {
        status = error.status || 503;
        throw error;
      } finally {
        t.page.active.delete(controller);
        res.removeListener("close", cancel);
        if (timing) {
          const end = performance.now();
          const ms = (a, b) => a === undefined || b === undefined ? null : Math.round((b - a) * 1000) / 1000;
          console.info(JSON.stringify({
            event: "rf_prediction", request: sha(op.id).slice(0, 16), at_ms: Date.now(), slots, status,
            queue_wait_ms: ms(timing.arrived, timing.acquired ?? end),
            dispatch_ms: ms(timing.acquired, end),
            recheck_ms: ms(timing.acquired, timing.issue),
            delegation_ms: ms(timing.issue, timing.granted),
            pre_send_check_ms: ms(timing.granted, timing.send),
            mcp_ms: ms(timing.send, timing.received),
            delivery_check_ms: ms(timing.received, end),
          }));
        }
      }
    }
    return nativeCall(t, op, data, hash);
  }
  async function nativeCall(t, op, data, hash, connected, timing, nativeAbort) {
    if (timing) timing.issue = performance.now();
    const grant = await auth("delegations", {
      agent_session: t.page.grant,
      operation_id: op.id,
      tool: data.tool,
      arguments_sha256: hash,
      workspace_session: t.session,
      turn_id: data.turn,
      call_id: data.call,
      confirmed: op.confirmed,
      workspace_generation: t.credential,
      turn_expires_ms: t.until,
      ...(["dft_job_status", "dft_job_result"].includes(data.tool) ? { job_id: data.arguments.job_id } : {}),
    });
    if (connected) {
      if (timing) timing.granted = performance.now();
      // Delegation is asynchronous. Recheck the original login, workspace
      // generation, cancellation and transport immediately before delivery.
      await original(t);
      connected();
      if (Date.now() >= grant.valid_until * 1000) throw deny(401, "tool_lease_expired");
    }
    if (timing) timing.send = performance.now();
    // The MCP gateway has its own HTTP connection to the native worker.
    // A workspace abort must explicitly cancel the same signed operation.
    const cancel = () => {
      void auth("delegations", {
        action: "cancel", agent_session: t.page.grant, operation_id: op.id,
        operation_token: grant.operation_token,
      }).catch(() => console.warn("Mixed RF cancellation was not acknowledged"));
    };
    nativeAbort?.addEventListener("abort", cancel, { once: true });
    let result;
    try {
      result = await mcp(
        "tools/call",
        { name: data.tool, arguments: data.arguments },
        grant.operation_token,
      );
    } finally {
      nativeAbort?.removeEventListener("abort", cancel);
    }
    if (timing) timing.received = performance.now();
    await original(t);
    if (Date.now() >= grant.valid_until * 1000) throw deny(401, "tool_lease_expired");
    if (isolated) {
      connected();
      const payload = result.structuredContent ?? JSON.parse(result.content?.[0]?.text);
      if (result.isError || Object.keys(payload.predictions ?? {}).length !== 1 ||
          !Number.isFinite(payload.predictions[tg]) || payload.units?.[tg] !== "°C")
        throw deny(502, "invalid_tg_result");
    }
    return result;
  }
  async function adapterCall(t, op, channel) {
    const canonical = JSON.stringify(ordered(op.args));
    const grant = await auth("delegations", {
      agent_session: t.page.grant,
      operation_id: op.id,
      tool: op.tool,
      arguments_sha256: sha(canonical),
      workspace_session: t.session,
      turn_id: op.turn,
      call_id: op.call,
      confirmed: op.confirmed ?? false,
      channel,
      workspace_generation: t.credential,
      turn_expires_ms: t.until,
      draft_id: op.draft_id ?? op.args.draft_id,
      revision: op.revision ?? op.args.revision,
      job_id: op.args.job_id,
    });
    const result = await adapters.rpc(
      op.name,
      "tools/call",
      { name: op.tool, arguments: op.args, _meta: { "nexpoly/arguments-json": canonical } },
      grant.operation_token,
    );
    await original(t);
    if (Date.now() >= grant.valid_until * 1000) throw deny(401, "tool_lease_expired");
    return result;
  }
  async function form(page, name, payload, credential) {
    const record = await adapters.formEvidence(name, payload, page, credential);
    const handle = begin(page, record.session, credential);
    const t = turns.get(handle);
    t.form = { ...record, id: randomUUID() };
    t.until = Math.min(t.until, Date.now() + 30_000);
    return {
      "x-nexpoly-form-action": handle,
      "x-nexpoly-tool-turn": begin(page, record.session, credential),
    };
  }
  // The native permission record comes from the scoped instance, including the saved
  // operation ID and actual (server generated) session and tool call association.
  async function confirm(page, path, query, payload) {
    const match = /^\/permission\/(per_[a-zA-Z0-9_-]+)\/reply$/.exec(path);
    if (!match) throw deny(403, "unsupported_confirmation");
    const data = JSON.parse(payload);
    if (!["once", "reject"].includes(data.reply)) throw deny(403, "single_confirmation_required");
    const token = (await readFile(page.route.tokenFile, "utf8")).trim();
    const permissions = await unix(
      page.route.socket,
      "GET",
      "/permission" + query,
      { authorization: "Bearer " + token },
      null,
    );
    const record = permissions.find((x) => x.id === match[1]);
    const op = record && approvals.get(record.metadata?.operation_id);
    if (
      !op ||
      record.sessionID !== op.turn.session ||
      record.tool?.callID !== op.call ||
      op.turn.page.login !== page.login ||
      op.turn.page.owner !== page.owner ||
      sha(JSON.stringify(ordered(record.metadata?.arguments))) !== op.hash
    )
      throw deny(403, "confirmation_owner_mismatch");
    await original(op.turn);
    op.confirmed = data.reply === "once";
  }
  try {
    for (const [user, socket] of Object.entries(config.peer_sockets)) {
      const server = http.createServer((req, res) =>
        handle(user, req, res)
          .then((result) => {
            if (res.headersSent || res.destroyed) return;
            res.writeHead(200, { "content-type": "application/json" });
            res.end(JSON.stringify(result));
          })
          .catch((err) => {
            if (res.headersSent || res.destroyed) return res.destroy();
            res.writeHead(err.status || 503);
            res.end("Tool access unavailable");
          }),
      );
      server.listen(socket);
      await once(server, "listening");
      servers.push(server);
      await chmod(socket, 0o666);
    }
  } catch (e) {
    drain();
    throw e;
  }
  return {
    begin,
    cancelPredictions,
    form,
    confirm,
    drain,
    close() {
      drain();
      // Ask the authority to cancel pending native tickets before closing
      // local MCP calls. Running computation still settles at the backend.
      for (const turn of turns.values()) turn.prediction?.abort();
      shutdown.abort();
      for (const server of servers) server.closeAllConnections();
    },
  };
}
