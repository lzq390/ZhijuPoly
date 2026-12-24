// Only the private router has the service credentials and original page handoff.
import http from "node:http";
import { once } from "node:events";
import { closeSync, constants, fstatSync, openSync, readSync } from "node:fs";
import { readFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { pipeline } from "node:stream/promises";
import { localModelQueue } from "./model-queue.mjs";

const uuid = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}";
const kb = "/kbs/" + uuid;
const doc = kb + "/documents/" + uuid;
const webRead = new RegExp(
  "^(?:/kbs|" + kb + "(?:/documents)?|" + doc + "(?:/download|/chunks/" + uuid + ")?|/mcp)$",
);
const webWrite = new RegExp("^(?:/kbs|" + kb + "/documents|/search|/mcp)$");
const deny = (status, msg) => Object.assign(Error(msg), { status });
// The model authority sets this only when it refused a reservation for shared
// stream capacity alone, before reserving or sending anything.
const CAPACITY = "x-nexpoly-model-capacity";
const digest = (value) => createHash("sha256").update(value).digest("hex");

function deepseekStreams(path) {
  let fd;
  try {
    fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const info = fstatSync(fd);
    if (info.isFile() && info.uid === process.getuid() && (info.mode & 0o7777) === 0o600 && info.size <= 3) {
      const data = Buffer.alloc(4);
      const value = data.toString("utf8", 0, readSync(fd, data));
      if (/^(3|5|10|20|30)\n?$/.test(value)) return Number(value);
    }
  } catch {
    // Never substitute the previous limit for a missing or invalid control file.
  } finally {
    if (fd !== undefined) closeSync(fd);
  }
  throw deny(503, "model_capacity_unavailable");
}

export async function services(config, validate, { requeueDelayMs = 500, rehearsalObserver } = {}) {
  if (!Number.isSafeInteger(requeueDelayMs) || requeueDelayMs < 10 || requeueDelayMs > 60000)
    throw Error("Invalid model requeue delay");
  const remote = config.deepseek_capacity_file !== undefined;
  const isolated = config.isolated_tg === true;
  if (process.env.NEXPOLY_DEV9001_RUNTIME === "1" && (!isolated || config.local_queue_owners !== 20 ||
      config.authority_socket !== "/run/dev9001/authority.sock" || rehearsalObserver !== undefined))
    throw Error("The 9001 model relay requires the private twenty-owner authority");
  if ((rehearsalObserver && !isolated) || (isolated && (remote || !config.modelCredential ||
      !config.authority_socket?.startsWith("/") || ![2,20].includes(config.local_queue_owners) ||
      config.local_batch_size !== (config.local_queue_owners === 2 ? 1 : 2))))
    throw Error("Invalid offline model configuration");
  const queue = remote ? localModelQueue(20, () => deepseekStreams(config.deepseek_capacity_file), 2, {backgroundDelayMs:750})
    : config.local_queue_owners ? localModelQueue(config.local_queue_owners, config.local_batch_size ?? 1, 1,
        {isolatedTg:isolated}) : null;
  const secrets = isolated ? {model:config.modelCredential} : {};
  for (const audience of isolated ? [] : ["knowledge", "model"]) {
    secrets[audience] = (await readFile(config[audience + "_key_file"], "utf8")).trim();
  }
  async function request(service, path, method, page, generation, data, type, signal, modelHeaders = {}) {
    if (isolated && service !== "model") throw deny(403, "knowledge_disabled");
    const req = http.request({
      socketPath: config.authority_socket,
      path: "/internal/openscience/m4/" + service + path,
      method,
      agent: false,
      signal,
      headers: {
        authorization: "Bearer " + secrets[service],
        "x-m4-handoff": page.grant,
        "x-m4-generation": generation,
        "content-length": data?.length || 0,
        "content-type": type || "application/json",
        ...modelHeaders,
      },
    });
    req.on("error", () => {});
    const response = once(req, "response");
    req.end(data);
    return (await response)[0];
  }
  async function relay(req, res, service, path, method, page, generation, data, type, modelHeaders, background = false, abort) {
    const controller = new AbortController();
    const close = () => controller.abort();
    page.active.add(controller);
    res.once("close", close);
    abort?.addEventListener("abort", close, {once:true});
    let timer, release, trace, source;
    const observe = (phase, status) => rehearsalObserver?.({
      phase, status, background, request:trace.request,
      ...(phase === "leave" && controller.signal.reason?.authorityDenied === true &&
        {reason:"authority_denied"}),
      session:digest(modelHeaders["x-m4-session"]).slice(0,16),
      turn:digest(modelHeaders["x-m4-turn"]).slice(0,16),
    });
    try {
      if (isolated && (abort?.aborted || res.destroyed)) throw deny(409, "turn_cancelled");
      await validate(page);
      timer = setInterval(async () => {
        try {
          await validate(page);
          if (digest((await readFile(page.route.tokenFile, "utf8")).trim()) !== generation) close();
        } catch {
          close();
        }
      }, 3000).unref();
      let arriving,
        waiting,
        requeueWait = requeueDelayMs;
      // One logical call enters and leaves the queue once. Internal requeues
      // are traced as local_model_requeue and keep the call counted as active.
      for (;;) {
        if (queue && modelHeaders) {
          const id = modelHeaders["x-m4-request"];
          if (!trace) {
            arriving = performance.now();
            trace = {request:digest(id).slice(0,16), owner:digest(page.user).slice(0,16), background};
            if (remote) {
              trace.session = digest(modelHeaders["x-m4-session"]).slice(0,16);
              console.info(JSON.stringify({event:"local_model_queue_enter", ...trace, at_ms:Date.now()}));
            }
          }
          try {
            const pending = waiting ?? queue(page.user, id, background, controller.signal,
              Number(modelHeaders["x-m4-turn-expires-ms"]));
            if (rehearsalObserver && queue.isWaiting(page.user, id)) observe("queued");
            release = await pending;
            waiting = undefined;
            observe("granted");
          } catch (error) {
            if (error.status === 429) observe("rejected", error.status);
            if (error.status === 429 || (remote && error.status))
              console.info(JSON.stringify({event:"local_model_rejected", ...trace, at_ms:Date.now(),
                ...(remote && {streams:queue.streams(), status:error.status}),
                reason:error.message, owner_jobs:error.owner_jobs}));
            throw error;
          }
          if (remote) trace.streams = queue.streams();
          const granted = performance.now();
          await validate(page);
          if (digest((await readFile(page.route.tokenFile, "utf8")).trim()) !== generation)
            throw deny(401, "workspace_generation_changed");
          controller.signal.throwIfAborted();
          if (Date.now() >= Number(modelHeaders["x-m4-turn-expires-ms"])) throw deny(401, "model_turn_expired");
          const dispatched = performance.now();
          observe("dispatch");
          console.info(JSON.stringify({event:"local_model_dispatch", ...trace, at_ms:Date.now(),
            wait_ms:Math.round(dispatched-arriving), queue_only_ms:Math.round(granted-arriving),
            recheck_ms:Math.round(dispatched-granted)}));
        }
        source = await request(
          service,
          path,
          method,
          page,
          generation,
          data,
          type,
          controller.signal,
          modelHeaders,
        );
        if (isolated) {
          source.on("error", close);
          // The private test observer only delays forwarding of a real stream.
          // No body, credentials or control over grants pass to the observer.
          controller.signal.throwIfAborted();
          const hold = observe("response", source.statusCode);
          if (hold) {
            // The observer may delay forwarding but never queue release on
            // cancellation, transport loss or revocation of the page.
            const aborted = Promise.withResolvers();
            controller.signal.addEventListener("abort", aborted.resolve, {once:true});
            try {
              await Promise.race([hold, aborted.promise]);
            } finally {
              controller.signal.removeEventListener("abort", aborted.resolve);
            }
          }
          controller.signal.throwIfAborted();
        }
        // A lower tier can land between this queue grant and the authority's
        // reservation. Queue the same request again instead of failing a call
        // that already waited its turn. Pass any other 429 through, and also this
        // one when the turn would expire before another attempt.
        const requeue = remote && release && source.statusCode === 429 && source.headers[CAPACITY] === "global" &&
          Date.now() + requeueWait < Number(modelHeaders["x-m4-turn-expires-ms"]);
        if (remote && trace)
          console.info(JSON.stringify({event:requeue ? "local_model_requeue" : "local_model_response", ...trace,
            at_ms:Date.now(), status:source.statusCode, ...(requeue && {wait_ms:requeueWait})}));
        if (!requeue) break;
        source.resume();
        // The queue keeps this call's ID, owner place and turn while it waits.
        arriving = performance.now();
        waiting = release.requeue(requeueWait);
        release = undefined;
        // Reservations this router cannot see, such as one left by a stopped
        // process, keep refusing. Back off up to the authority's Retry-After.
        requeueWait = Math.min(requeueWait * 2, 5000);
      }
      await validate(page);
      if (source.statusCode >= 300 && source.statusCode < 400) {
        source.destroy();
        throw deny(502, "service_redirect_denied");
      }
      const headers = {
        "content-type": source.headers["content-type"] || "application/octet-stream",
        "cache-control": "no-store",
        "x-content-type-options": "nosniff",
        "x-accel-buffering": "no",
      };
      for (const key of ["content-disposition", "retry-after"])
        if (source.headers[key]) headers[key] = source.headers[key];
      const unconfirmed = source.headers["x-nexpoly-unconfirmed-model-request"];
      if (service === "model" && source.statusCode === 422 && unconfirmed &&
          unconfirmed === modelHeaders?.["x-m4-request"])
        headers["x-nexpoly-unconfirmed-model-request"] = unconfirmed;
      res.writeHead(source.statusCode, headers);
      res.flushHeaders();
      await pipeline(source, res, { signal: controller.signal });
    } finally {
      clearInterval(timer);
      controller.abort();
      abort?.removeEventListener("abort", close);
      if (isolated && source && !source.complete) source.destroy();
      release?.();
      if (trace) observe("leave");
      if (remote && trace)
        console.info(JSON.stringify({event:"local_model_queue_leave", ...trace, streams:queue.streams(), at_ms:Date.now()}));
      page.active.delete(controller);
      res.removeListener("close", close);
    }
  }
  return {
    async browser(req, res, url, page, readBody, origin) {
      if (isolated) throw deny(403, "browser_model_access_disabled");
      const usage = url.pathname === "/openscience-api/m4/model/usage";
      const path = usage ? "/usage" : url.pathname.slice("/knowledge-api".length);
      if (
        !(usage
          ? req.method === "GET"
          : (req.method === "POST" && webWrite.test(path)) || (req.method === "GET" && webRead.test(path)))
      )
        throw deny(403, "m4_route_disabled");
      if (
        req.method === "POST" &&
        (req.headers.origin !== origin || req.headers["x-nexpoly-page"] !== page.key)
      )
        throw deny(403, "write_origin_denied");
      url.searchParams.delete("np_page");
      if (url.search) throw deny(400, "unexpected_service_query");
      const token = (await readFile(page.route.tokenFile, "utf8")).trim();
      const data = req.method === "POST" ? await readBody(req, 280 * 1024) : undefined;
      return relay(
        req,
        res,
        usage ? "model" : "knowledge",
        path,
        req.method,
        page,
        digest(token),
        data,
        req.headers["content-type"],
      );
    },
    async model(req, res, turn, readBody) {
      if (!["/v1/chat/completions", "/v1/responses"].includes(req.url) || req.method !== "POST")
        throw deny(403, "model_route_disabled");
      const session = req.headers["x-m4-session"],
        message = req.headers["x-m4-turn"],
        id = req.headers["x-m4-request"];
      if (
        turn.form ||
        turn.session !== session ||
        (turn.message && turn.message !== message) ||
        !/^msg_[\w-]{1,120}$/.test(message || "") ||
        !new RegExp("^" + uuid + "$").test(id || "")
      )
        throw deny(403, "model_turn_mismatch");
      turn.message = message;
      const input = await readBody(req, 2 * 1024 * 1024);
      if (isolated && JSON.parse(input).model !== "qwen2.5-7b-instruct")
        throw deny(403, "offline_model_required");
      return relay(
        req,
        res,
        "model",
        req.url,
        "POST",
        turn.page,
        turn.credential,
        input,
        "application/json",
        {
          "x-m4-session": session,
          "x-m4-turn": message,
          "x-m4-request": id,
          "x-m4-turn-expires-ms": String(turn.until),
        },
        req.headers["x-m4-background"] === "1",
        isolated ? turn.prediction.signal : undefined,
      );
    },
    async knowledge(t, method, params) {
      const obj = Buffer.from(JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }));
      const source = await request(
        "knowledge",
        "/mcp",
        "POST",
        t.page,
        t.credential,
        obj,
        "application/json",
        AbortSignal.timeout(15000),
      );
      if (source.statusCode !== 200) {
        source.destroy();
        throw deny(403, "knowledge_access_denied");
      }
      const parts = [];
      for await (const part of source) parts.push(part);
      const reply = JSON.parse(Buffer.concat(parts));
      if (reply.error || !reply.result) throw deny(403, "knowledge_operation_denied");
      return reply.result;
    },
  };
}
