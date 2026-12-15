// One synchronized model turn per user after independent browser logins.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { readFile, writeFile, open } from "node:fs/promises";
import { readFileSync } from "node:fs";
import { resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { modelVerdict, mayAbortSyntheticTurn, modelDeliveryMetrics, plainAnswerFormat, observeModelAnswer,
  modelWaveAcceptance, cancellationTimingVerified, predictionWorkload, predictionEvidence, waveDrained,
  predictionPresentationSummary } from "./openscience_model_queue_status.mjs";
import { observePredictionCard, predictionPresentation } from "./openscience_prediction_visibility.mjs";
import { waitForWave } from "./openscience_wave_gate.mjs";
import { safeErrorKind } from "./openscience_platform_result.mjs";
import { setTimeout as sleep } from "node:timers/promises";
import { developmentBrowser, enrolledMembers, retainedBindings } from "./openscience_dev_browser.mjs";
import { modelWorkload, expectedFact } from "./openscience_model_workload.mjs";

const dir = dirname(fileURLToPath(import.meta.url));
const { values } = parseArgs({
  options: {
    state: { type: "string" },
    output: { type: "string" },
    users: { type: "string", default: "20" },
    "window-seconds": { type: "string", default: "930" },
    "gate-prefix": { type: "string" },
    preflight: { type: "boolean", default: false },
    deepseek: { type: "boolean", default: false },
    "rf-card": { type: "boolean", default: false },
    workload: { type: "string", default: "short" },
    "cancel-check": { type: "boolean", default: false },
  },
});
const remote = values.deepseek;
const rf = values.workload === "rf";
const rfCard = values["rf-card"];
assert.ok(!rfCard || (remote && rf), "--rf-card requires --deepseek --workload rf");
assert.ok((remote ? ["short", "rf"] : ["short", "mixed"]).includes(values.workload));
const state = resolve(values.state),
  output = values.output;
const ownerCount = Number(values.users),
  budgetSeconds = Number(values["window-seconds"]);
assert.ok(
  [1, 2, 20].includes(ownerCount) &&
    Number.isInteger(budgetSeconds) &&
    budgetSeconds >= 300 &&
    budgetSeconds <= 960,
);
assert.ok(!values["cancel-check"] || (!remote && ownerCount === 2 && !values["gate-prefix"]));
const stack = JSON.parse(await readFile(resolve(state, "running.json")));
const priority = remote && stack.deepseek_model_queue?.foreground_priority === true;
const active = enrolledMembers(stack).slice(0, ownerCount);
const registry = JSON.parse(await readFile(resolve(stack.registry, "registry.json")));
const bindings = retainedBindings(stack, registry);
const digest = (x) => createHash("sha256").update(x).digest("hex");
assert.ok(
  stack.environment === "deploy-m6" &&
    stack.capacity_twenty &&
    stack.m4 &&
    stack.platform_dir &&
    active.length === ownerCount,
);
const gpuTrial = stack.model_id === "qwen2.5-7b-instruct";
if (remote) {
  assert.equal(stack.model_id, "deepseek-v4-flash-agent");
  // retainedBindings has already verified each source, ext4 UUID, mount and owner.
  assert.ok(stack.quota_files && registry.format === 7, "Use the independently mounted ext4 station");
  assert.match(stack.model_route_sha256, /^[0-9a-f]{64}$/);
  assert.equal(stack.deepseek_model_queue.owners, 20);
  assert.equal(stack.deepseek_model_queue.per_owner_streams, 2);
  assert.equal(stack.deepseek_model_queue.stream_answers, true);
  assert.ok(!stack.local_model_queue);
} else {
  assert.ok(gpuTrial || stack.model_id === "qwen2.5-7b", "Remote inference requires explicit --deepseek");
  assert.match(stack.model_manifest_sha256, /^[0-9a-f]{64}$/);
}
const docker = (...args) => execFileSync("docker", args, { encoding: "utf8" });
function worker(exactId) {
  const ids = exactId
    ? [exactId]
    : docker("ps", "-q", "--filter", "label=org.nexpoly.m2.deployment=" + stack.deployment)
        .trim()
        .split(/\s+/);
  const list = JSON.parse(docker("inspect", ...ids)).filter((o) =>
    o.Mounts.some((m) => m.Destination === (remote ? "/m4receipts" : "/model")),
  );
  assert.equal(list.length, 1);
  const o = list[0],
    cfg = o.HostConfig;
  assert.equal(o.Image, stack.model_image);
  assert.equal(cfg.NetworkMode, "none");
  assert.ok(o.Config.Env.includes("HF_HUB_OFFLINE=1"));
  const devices = cfg.DeviceRequests ?? [];
  let physicalGpu = null;
  if (gpuTrial) {
    const queue = stack.local_model_queue;
    assert.equal(queue.device, "cuda:0");
    assert.ok([1, 2, 3].includes(queue.streams));
    if (queue.stream_answers) assert.ok(o.Config.Env.includes("M4_LOCAL_BATCH_SIZE=" + queue.streams));
    assert.match(queue.gpu_uuid, /^GPU-[0-9a-f-]{36}$/i);
    assert.equal(devices.length, 1);
    assert.deepEqual(devices[0].DeviceIDs, [queue.gpu_uuid]);
    assert.ok(devices[0].Capabilities.some(cap => cap.includes("gpu")));
    const gpuInfo = execFileSync("nvidia-smi", ["--id=" + queue.gpu_uuid, "--query-gpu=index,name,uuid",
      "--format=csv,noheader,nounits"], {encoding: "utf8", timeout: 8000}).trim().split(/,\s*/);
    assert.equal(gpuInfo.length, 3);
    assert.match(gpuInfo[0], /^\d+$/);
    assert.equal(gpuInfo[2], queue.gpu_uuid);
    physicalGpu = {host_index: Number(gpuInfo[0]), name: gpuInfo[1], uuid_sha256: digest(gpuInfo[2])};
    for (const pin of ["CUDA_VISIBLE_DEVICES=0", "NVIDIA_VISIBLE_DEVICES=" + queue.gpu_uuid,
      "NVIDIA_DRIVER_CAPABILITIES=compute,utility", "M4_LOCAL_MODEL=" + stack.model_id, "M4_LOCAL_MODEL_QUEUE=1"]) {
      assert.ok(o.Config.Env.includes(pin), "Inconsistent single-GPU model environment");
    }
  } else {
    assert.deepEqual(devices, []);
    assert.ok(o.Config.Env.includes("CUDA_VISIBLE_DEVICES="));
  }
  let streams;
  if (remote) {
    assert.ok(o.Config.Cmd.includes("app.auth.openscience_m4_provider_deepseek:create_app"));
    assert.ok(o.Config.Env.includes("M4_DEEPSEEK_TIMING=1"));
    assert.ok(!o.Mounts.some(m => m.Destination === "/model"));
    for (const path of ["/m4egress", "/m4-upstream-key"])
      assert.equal(o.Mounts.find(m => m.Destination === path)?.RW, false);
    assert.equal(o.Mounts.find(m => m.Destination === "/m4receipts").Source, resolve(state, "m4-model-receipts"));
    streams = Number(readFileSync(stack.deepseek_model_queue.capacity_file, "utf8").trim());
    assert.ok([3, 5, 10, 20, 30].includes(streams));
    assert.equal(o.State.Running, true);
  } else {
    assert.ok(o.Config.Cmd.includes("app.auth.openscience_m4_provider:create_app"));
    assert.equal(o.Mounts.find((m) => m.Destination === "/model").RW, false);
  }
  let resources = null;
  if (o.State.Running) {
    const cgpath = readFileSync("/proc/" + o.State.Pid + "/cgroup", "utf8")
      .trim()
      .split("::")
      .at(-1);
    const cgroup = "/sys/fs/cgroup" + cgpath;
    resources = {
      memory_current: Number(readFileSync(cgroup + "/memory.current", "utf8")),
      memory_peak: Number(readFileSync(cgroup + "/memory.peak", "utf8")),
      events: Object.fromEntries(
        readFileSync(cgroup + "/memory.events", "utf8")
          .trim()
          .split("\n")
          .map((line) => line.split(" ")),
      ),
    };
  }
  return {
    container: o.Id.slice(0, 12),
    resources,
    isolated_network: cfg.NetworkMode,
    cpu_limit: cfg.NanoCpus / 1e9,
    cpuset: cfg.CpusetCpus,
    numa: cfg.CpusetMems,
    memory_limit: cfg.Memory,
    model: stack.model_id,
    ...(remote ? {streams, model_route_sha256: stack.model_route_sha256, independent_ext4: true} :
      {weights_readonly: true, model_manifest_sha256: stack.model_manifest_sha256}),
    gpu_hidden: !gpuTrial,
    device: remote ? "deepseek-api" : gpuTrial ? "cuda:0" : "cpu",
    physical_gpu: physicalGpu,
    hf_offline: true,
    oom_killed: o.State.OOMKilled,
    running: o.State.Running,
  };
}
const workerBefore = worker();
const reconcile = (actors, final = false, drain = false) => {
  const sess = Object.fromEntries(
    actors.map((a) => [
      a.session,
      { tag: a.tag, login: a.session_id, owner: a.user_id, generation: a.generation,
        ...(remote && final && { turn: a.turn, prediction: a.prediction }) },
    ]),
  );
  return JSON.parse(
    execFileSync("python3", [resolve(dir, "openscience_model_queue_ledger.py")], {
      encoding: "utf8",
      input: JSON.stringify({
        sessions: sess,
        pg: stack.pg,
        deployment: stack.deployment,
        state,
        final,
        drain,
        deepseek: remote,
        workload: values.workload,
        streams: workerBefore.streams,
        worker: workerBefore.container,
        start: final || drain ? capture.wave_start : null,
      }),
    }),
  );
};
if (values.preflight || remote) assert.equal(reconcile([]).sessions_with_rows, 0);
if (values.preflight) {
  console.log(JSON.stringify(workerBefore));
  process.exit(0);
}
assert.equal(stack.platform_server_tls, true, "Use the dedicated station with pinned TLS");
const run = randomUUID();
const capture = {
  run,
  began: new Date().toISOString(),
  status: "preparing",
  worker_before: workerBefore,
  planned: ownerCount,
  workload: values.workload,
  budget_seconds: budgetSeconds,
  paths: {
    model_route: "private workspace POST /session/{id}/message",
    business: "/api/v1/database-browser/structure-property?page_size=1",
    health: "/health",
  },
  accounts: [],
  neighbors: [],
};
await (await open(output, "wx", 0o600)).close();
const save = () => writeFile(output, JSON.stringify(capture, null, 2), { mode: 0o600 });
await save();
const { browser, device, app, login, workbench } = await developmentBrowser(state, stack, [], {
  nativeCache: true,
});
const actors = [];
const suffix = "?directory=" + encodeURIComponent("/openscience/files/general");
async function prepare(member, i) {
  const c = await device();
  try {
    const p = await app(c);
    const tag = "abcdefghijklmnopqrst"[i];
    const identity = await login(p, member.username, tag);
    assert.equal(identity.user_id, member.user_id);
    await p.locator(".np-sidebar-desktop").getByRole("button", { name: "智能助手", exact: true }).click();
    const f = await workbench(p);
    const title = (remote ? "Model capacity " : "Local model capacity ") + run + " " + tag;
    const session = await f.evaluate(
      async ({ title, suffix }) => {
        const r = await fetch("/openscience-api/session" + suffix, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title }),
          signal: AbortSignal.timeout(15000),
        });
        if (r.status !== 200) throw Error("session-init-" + r.status);
        return (await r.json()).id;
      },
      { suffix, title },
    );
    assert.match(session, /^ses_[a-zA-Z0-9_-]+$/);
    await p
      .getByRole("button", { name: title, exact: true })
      .click({ timeout: 25000 });
    await f.waitForFunction((s) => location.pathname === "/chat/" + s, session, { timeout: 20000 });
    const workload = rf ? predictionWorkload(tag) : modelWorkload(tag, values.workload);
    await f.evaluate(observeModelAnswer, {session, readablePattern: workload.readablePattern});
    if (rfCard) await f.evaluate(observePredictionCard, session);
    const secret = await readFile(
      resolve(stack.registry, bindings[member.user_id].workspace_id, "secret/token"),
    );
    return { tag, ...workload, p, f, session, generation: digest(digest(secret)), ...identity };
  } catch (error) {
    await c.close().catch(() => {});
    throw error;
  }
}
async function prepareOrRetry(member, index) {
  try {
    return await prepare(member, index);
  } catch {
    // This retry only signs into a new browser context before the prompt barrier.
    capture.setup_retries ??= [];
    capture.setup_retries.push("abcdefghijklmnopqrst"[index]);
    return prepare(member, index);
  }
}
const route = (a) => "/openscience-api/session/" + a.session + "/message" + suffix;
async function submit(a, t0) {
  const outcome = await a.f.evaluate(
    async ({ path, t0, question, model, budgetSeconds }) => {
      await new Promise((done) => setTimeout(done, Math.max(0, t0 - Date.now())));
      const start = Date.now();
      if (window.__npLocalModelObservation) window.__npLocalModelObservation.armed = true;
      try {
        const r = await fetch(path, {
          method: "POST",
          redirect: "error",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            model: { providerID: "m4local", modelID: model },
            parts: [{ type: "text", text: question }],
          }),
          signal: AbortSignal.timeout(Math.max(1000, t0 + 1000 * budgetSeconds - Date.now())),
        });
        const body = await r.text();
        const end = Date.now();
        let posted;
        try {
          posted = JSON.parse(body);
        } catch {}
        const parent = posted?.info?.parentID;
        const seen = window.__npLocalModelObservation;
        const turns = seen ? [...seen.turns.values()] : [];
        const own = parent ? seen?.turns.get(parent) : turns.length === 1 ? turns[0] : null;
        const answer =
          posted?.parts
            ?.filter((p) => p.type === "text" && !p.synthetic)
            .map((p) => p.text)
            .join(" ") ?? "";
        const canon = (s) => s.trim().replace(/\s+/g, " ");
        return {
          start_ms: start,
          http: r.status,
          post_ms: end - start,
          body_bytes: body.length,
          measuredAnswer: answer,
          post_evidence: {
            native_finish: posted?.info?.finish ?? null,
            native_terminal_epoch_ms: posted?.info?.time?.completed ?? null,
            first_visible_epoch_ms: seen?.first ?? null,
            readable_visible_epoch_ms: seen?.readable ?? null,
            last_render_at_post_epoch_ms: own?.last_text_epoch_ms ?? null,
            content_length: answer.length,
            observed_length: own?.text?.length ?? null,
            full_text_matched_at_post: Boolean(answer && own?.text && canon(answer) === canon(own.text)),
            native_tool_count: posted?.parts?.filter((p) => p.type === "tool")?.length ?? null,
          },
        };
      } catch (e) {
        return { start_ms: start, http: null, post_ms: Date.now() - start, error: e.name };
      }
    },
    { path: route(a), t0, question: a.question, model: stack.model_id, budgetSeconds },
  );
  const {measuredAnswer, ...record} = outcome;
  if (!rf && record.post_evidence) record.post_evidence.affirmative_fact = expectedFact(a.kind, measuredAnswer);
  return { tag: a.tag, workload_case: a.kind, ...record };
}
async function history(a) {
  return a.f
    .evaluate(
      async ({ path, question, model, remote, rf, rfCard }) => {
        const r = await fetch(path, { signal: AbortSignal.timeout(45000) });
        if (!r.ok) return { history_http: r.status };
        const messages = await r.json(),
          users = messages.filter(
            (m) => m.info.role === "user" && m.parts.some((p) => p.type === "text" && p.text === question),
          );
        const assistants =
          users.length === 1
            ? messages.filter((m) => m.info.role === "assistant" && m.info.parentID === users[0].info.id)
            : [];
        const last = assistants.at(-1);
        const tools = assistants.flatMap(a => a.parts.filter(p => p.type === "tool"));
        const body =
          last?.parts
            .filter((p) => p.type === "text" && !p.synthetic)
            .map((p) => p.text)
            .join(" ") ?? "";
        const err = last?.info.error;
        // Keep operational categories only. Provider headers/messages can include credentials.
        const msg = err ? JSON.stringify(err) : "";
        const category = err
          ? /429|worker_busy|capacity|too many|concurren|budget|stream limit|rate.?limit/i.test(msg)
            ? "admission_limit"
            : /401|403|forbid|unauth/i.test(msg)
              ? "authorization"
              : /abort|cancel/i.test(msg)
                ? "aborted"
                : "assistant_error"
          : null;
        const completed = Boolean(last?.info.time?.completed);
        const validTerminal =
          completed &&
          !err &&
          last.info.finish === "stop" &&
          tools.length === (rf ? 1 : 0) &&
          assistants.every(m => !m.info.error && m.info.modelID === model && m.info.providerID === "m4local");
        const started = users[0]?.info.time?.created,
          finished = last?.info.time?.completed;
        const turn = users[0]?.info.id;
        // Native builds may place the group on the initiating user or its assistant message.
        const ids = [turn, last?.info.id].filter(Boolean);
        const candidates = ids.flatMap((id) => [
            ...document.querySelectorAll(
              '[data-message-id="' + CSS.escape(id) + '"] [data-slot="session-turn-markdown"]',
            ),
          ])
          .filter((node) => node.getClientRects().length && node.checkVisibility({visibilityProperty:true, opacityProperty:true}));
        const text = body.trim();
        const canon = value => remote ? value.replace(/\*\*|__/g, "").trim().replace(/\s+/g, " ") : value;
        const ownTurns = ids.map(id => window.__npLocalModelObservation?.turns.get(id)).filter(Boolean);
        // RF can render a Markdown table. Verify the stored and displayed readings
        // independently against the native result after leaving the browser context.
        const matches = ownTurns.filter(item => item.text && (rf || canon(item.text) === canon(text)) &&
          candidates.some(node => node.innerText.trim() === item.text));
        const renderedMatches = Boolean(text && matches.length);
        const finalVisible = renderedMatches && matches.length === 1 ? matches[0].last_text_epoch_ms : null;
        const first = ownTurns.map(item => item.first).filter(Number.isFinite);
        const readable = ownTurns.map(item => item.readable).filter(Number.isFinite);
        const render = matches.length === 1 ? matches[0].text : "";
        return {
          measured_text: text,
          measured_turn: turn,
          measured_render: render,
          measured_presentation: rfCard && tools.length === 1 && tools[0].messageID === assistants[0]?.info.id
            ? window.__npLocalModelObservation?.prediction?.snapshot(turn, last?.info.id, tools[0], text, render) : null,
          measured_tool: rf && tools.length === 1 ? tools[0] : null,
          ...(rf && {prediction_recovery: Boolean(last?.parts.some(p => p.metadata?.nexpolyPredictionRecovery))}),
          rendered_matches: renderedMatches,
          rendered_whitespace_matches: Boolean(
            text &&
            candidates.some(
              (node) => node.innerText.trim().replace(/\s+/g, " ") === text.replace(/\s+/g, " "),
            ),
          ),
          final_visible_epoch_ms: finalVisible,
          complete_visible_epoch_ms: finished && finalVisible ? Math.max(finished, finalVisible) : null,
          visible_partial_before_final: Boolean(matches.length === 1 && matches[0].liveFirst < finalVisible &&
            matches[0].liveFirstText && text.startsWith(matches[0].liveFirstText) && matches[0].liveFirstText.length < text.length),
          live_first_epoch_ms: matches.length === 1 ? matches[0].liveFirst ?? null : null,
          first_visible_epoch: first.length ? Math.min(...first) : null,
          readable_visible_epoch: readable.length ? Math.min(...readable) : null,
          history_http: 200,
          user_messages: messages.filter(m => m.info.role === "user").length,
          assistant_messages: assistants.length,
          completed,
          valid_answer: validTerminal,
          answer_length: body.length,
          colour_present: /\bwhite\b/i.test(body),
          plain_text_ends_sentence: /[.!?。！？]$/.test(body.trim()),
          has_wire_or_system_markup: /<\/?tool|<\/?system[-_]|capability_gateway_|[{}]/i.test(body),
          tool_parts: tools.length,
          error_category: category,
          reply_ms: finished && started ? finished - started : null,
          finish: last?.info.finish ?? null,
          user_message_epoch_ms: started ?? null,
          terminal_epoch_ms: finished ?? null,
        };
      },
      { path: route(a), question: a.question, model: stack.model_id, remote, rf, rfCard },
    )
    .then(({measured_text, measured_turn, measured_render, measured_tool, measured_presentation, ...evidence}) => {
      if (typeof measured_text !== "string") return evidence;
      a.turn = measured_turn;
      if (rf) {
        const prediction = predictionEvidence(a.smiles, measured_tool, measured_text, measured_render, evidence.finish);
        a.prediction = prediction && {call: prediction.call, tg_c: prediction.tg_c};
        evidence.prediction_answer_verified = Boolean(prediction?.matched);
        evidence.tool_start_epoch_ms = prediction?.start ?? null;
        evidence.tool_end_epoch_ms = prediction?.end ?? null;
        if (rfCard) evidence.rf_presentation = predictionPresentation(measured_presentation, prediction,
          a.smiles, measured_text, evidence);
        evidence.rendered_matches &&= evidence.prediction_answer_verified;
      }
      return {...evidence, valid_answer: evidence.valid_answer &&
          (rf ? evidence.prediction_answer_verified : expectedFact(a.kind, measured_text)), plain_answer_format: plainAnswerFormat(measured_text),
        native_answer_sha256: digest(measured_text),
        whitespace_normalized_answer_sha256: digest(measured_text.replace(/\s+/g, " "))};
    })
    .catch((e) => ({
      history_http: null,
      history_timeout: /timed out|TimeoutError/i.test(String(e.message)),
    }));
}
async function abortOwnSession(actor) {
  return actor.f.evaluate(
    async (path) => {
      const at = Date.now();
      const response = await fetch(path, { method: "POST", signal: AbortSignal.timeout(6000) });
      return { abort_started_epoch_ms: at, abort_http: response.status, abort_response_epoch_ms: Date.now() };
    },
    "/openscience-api/session/" + actor.session + "/abort" + suffix,
  );
}

async function cancelAfterPhysicalStart(actors, t0) {
  // Identify an executing foreground forward pass by matching its ledger row to this exact worker's log.
  while (Date.now() < t0 + 45000) {
    await sleep(170);
    const ledger = reconcile(actors, true);
    for (const actor of actors) {
      const row = ledger.per_owner[actor.tag].rows.find(
        (r) =>
          r.background === false &&
          r.state === "reserved" &&
          r.physical_prefill_epoch_ms &&
          !r.physical_finish_epoch_ms,
      );
      if (row) return { tag: actor.tag, ...row, ...(await abortOwnSession(actor)) };
    }
  }
  return { observed_executing_foreground: false };
}

async function workspaceStatus(a) {
  return a.f
    .evaluate(
      async ({ suffix, session }) => {
        const r = await fetch("/openscience-api/session/status" + suffix, {
          signal: AbortSignal.timeout(5000),
        });
        if (!r.ok) return { http: r.status };
        const status = (await r.json())[session];
        if (!status) return { type: "idle" };
        const type = ["retry", "busy", "idle"].includes(status.type) ? status.type : "other";
        return {
          type,
          retry_attempt: type === "retry" ? status.attempt : null,
          limit_message:
            type === "retry"
              ? /429|too many|concurren|budget|stream limit|rate.?limit/i.test(status.message ?? "")
              : null,
        };
      },
      { suffix, session: a.session },
    )
    .catch(() => ({ unavailable: true }));
}
async function neighbor(a) {
  return a.p
    .evaluate(async (context) => {
      const out = { at: Date.now() };
      await Promise.all(
        [
          ["business", "/api/v1/database-browser/structure-property?page_size=1"],
          ["health", "/health"],
        ].map(async ([name, path]) => {
          const t = performance.now();
          try {
            const r = await fetch(path, {
              headers: name === "business" ? { "X-Session-Context": context } : undefined,
              signal: AbortSignal.timeout(8000),
            });
            const data = await r.json();
            out[name] = {
              http: r.status,
              ok: r.ok && (name === "health" || (data.total_records > 0 && data.results?.length === 1)),
              ms: Math.round(performance.now() - t),
            };
          } catch (e) {
            out[name] = { http: null, ok: false, ms: Math.round(performance.now() - t), failure: e.name };
          }
        }),
      );
      return out;
    }, a.session_id)
    .catch(() => ({ at: Date.now(), failed: true }));
}
const pct = (x, q) => (x.length ? x.sort((a, b) => a - b)[Math.ceil(x.length * q) - 1] : null);
try {
  // Setup is outside the timed wave; only the model POST uses a common start time.
  for (let i = 0; i < active.length; i += 5)
    actors.push(...(await Promise.all(active.slice(i, i + 5).map((m, j) => prepareOrRetry(m, i + j)))));
  assert.equal(new Set(actors.map((a) => a.session)).size, ownerCount);
  capture.prepared = actors.length;
  capture.barrier = await waitForWave(values["gate-prefix"], "first", ownerCount, actors.length);
  const t0 = capture.barrier?.planned_epoch_ms ?? Date.now() + 350;
  capture.wave_start = new Date(t0).toISOString();
  capture.status = "running";
  console.log(ownerCount + " private sessions prepared; one synchronized wave at " + capture.wave_start);
  const submissions = new Map();
  const running = actors.map((a) =>
    submit(a, t0)
      .then((r) => submissions.set(a.tag, r))
      .catch(() => submissions.set(a.tag, { tag: a.tag, transport_error: true })),
  );
  await save();
  if (values["cancel-check"]) capture.cancel = await cancelAfterPhysicalStart(actors, t0);
  let nextLedger = t0 + 10000,
    sample = 0,
    allTerminal = false;
  let checkpoint = false;
  capture.progress = [];
  do {
    await sleep(4000);
    capture.neighbors.push(await neighbor(actors[sample++ % actors.length]));
    if (Date.now() >= nextLedger) {
      const snap = reconcile(actors);
      const status = await Promise.all(
        actors.map(async (a) => ({ tag: a.tag, ...(await workspaceStatus(a)) })),
      );
      capture.progress.push({
        at: snap.query_at,
        states: snap.states,
        reasons: snap.reasons,
        workspace_status: status,
      });
      await save();
      nextLedger = Date.now() + 14000;
    }
    if (!checkpoint && Date.now() >= t0 + 300000) {
      checkpoint = true;
      const snapshot = await Promise.all(actors.map(async (a) => ({ tag: a.tag, ...(await history(a)) })));
      capture.five_minute_checkpoint = {
        at: new Date().toISOString(),
        success: snapshot.filter((r) => r.valid_answer).length,
        accounts: snapshot,
      };
      await save();
    }
    if (submissions.size === ownerCount) {
      const histories = await Promise.all(actors.map(history));
      allTerminal = histories.every(
        (h, i) =>
          h.completed ||
          h.error_category ||
          (h.history_http === 200 && h.user_messages === 0 && submissions.get(actors[i].tag)?.http >= 400),
      );
    }
  } while (!allTerminal && Date.now() < t0 + budgetSeconds * 1000);
  await Promise.allSettled(running);
  capture.dom = Object.fromEntries(
    await Promise.all(
      actors.map(async (a) => [
        a.tag,
        await a.f
          .evaluate(async () => {
            const seen = window.__npLocalModelObservation;
            return {
              first_visible_epoch_ms: seen?.first ?? null,
              readable_visible_epoch_ms: seen?.readable ?? null,
              presentation: seen?.presentation ?? null,
              renders: seen
                ? await Promise.all(
                    [...seen.turns.values()].filter(v => v.text).map(async (v) => ({
                      first_final_md_epoch_ms: v.summaryFirst,
                      first_live_epoch_ms: v.liveFirst ?? null,
                      first_live_length: v.liveFirstText?.length ?? null,
                      first_step_md_epoch_ms: v.stepFirst ?? null,
                      last_text_epoch_ms: v.last_text_epoch_ms,
                      characters: v.text.length,
                      text_sha256: Array.from(
                        new Uint8Array(
                          await crypto.subtle.digest("SHA-256", new TextEncoder().encode(v.text)),
                        ),
                        (n) => n.toString(16).padStart(2, "0"),
                      ).join(""),
                    })),
                  )
                : [],
            };
          })
          .catch(() => null),
      ]),
    ),
  );
  const verdicts = await Promise.all(
    actors.map(async (a) => {
      const r = await history(a);
      const post = submissions.get(a.tag);
      const verdict = modelVerdict(r, post);
      return {
        ...(rfCard && {workload_case: "rf", rf_presentation: {}}),
        ...post,
        ...r,
        verdict,
        complete_visible_ms: r.complete_visible_epoch_ms ? r.complete_visible_epoch_ms - post.start_ms : null,
        first_visible_ms: r.first_visible_epoch ? r.first_visible_epoch - post.start_ms : null,
        readable_visible_ms: r.readable_visible_epoch ? r.readable_visible_epoch - post.start_ms : null,
      };
    }),
  );
  capture.accounts = verdicts;
  capture.observation_ended = new Date().toISOString();
  capture.ledger_before_cleanup = reconcile(actors, false, priority);
  await save();
  // Stop only unfinished synthetic sessions after their observed deadline, once apiece.
  const candidates = verdicts.filter(
    (r) => !r.http && ["history_unverified", "no_terminal_reply_at_deadline"].includes(r.verdict),
  );
  capture.cleanup = (
    await Promise.all(
      candidates.map(async (r) => {
        const actor = actors.find((a) => a.tag === r.tag);
        const state = await workspaceStatus(actor);
        if (!mayAbortSyntheticTurn(r.verdict, r, state, Date.now(), t0 + budgetSeconds * 1000)) return null;
        return { tag: r.tag, observed_workspace: state.type, ...(await abortOwnSession(actor)) };
      }),
    )
  ).filter(Boolean);
  let drainedSnapshot;
  if (remote) {
    // The foreground POST can finish while the same turn still has title
    // requests queued. Keep the logins alive for billing reconciliation.
    // The user-facing timers above are frozen before this wait.
    const settlementStart = Date.now();
    const deadline = Math.min(t0 + budgetSeconds * 1000, settlementStart + 270000);
    let previous = capture.ledger_before_cleanup;
    do {
      await sleep(1800);
      const next = reconcile(actors, false, priority);
      if (priority ? waveDrained(previous, next) : !next.states.reserved && !previous.states.reserved &&
          JSON.stringify(next.states) === JSON.stringify(previous.states)) {
        drainedSnapshot = next;
        break;
      }
      previous = next;
    } while (Date.now() < deadline);
    capture.settlement_wait_ms = Date.now() - settlementStart;
  } else await sleep(1800);
  capture.ledger = reconcile(actors, true);
  capture.worker_after = worker(workerBefore.container);
  if (remote) assert.equal(capture.worker_after.streams, workerBefore.streams);
  const starts = verdicts.map((r) => r.start_ms).filter(Number.isFinite);
  capture.summary = {
    submissions: starts.length,
    start_spread_ms: starts.length ? Math.max(...starts) - Math.min(...starts) : null,
    exactly_one_persisted: verdicts.filter((r) => r.user_messages === 1).length,
    verdicts: Object.fromEntries(
      [...new Set(verdicts.map((a) => a.verdict))].map((k) => [
        k,
        verdicts.filter((a) => a.verdict === k).length,
      ]),
    ),
    reply_ms_p95_success: pct(
      verdicts
        .filter((r) => r.valid_answer)
        .map((r) => r.reply_ms)
        .filter(Number.isFinite),
      0.95,
    ),
    neighbor_samples: capture.neighbors.length,
  };
  for (const key of ["business", "health"]) {
    const part = capture.neighbors.map((n) => n[key]).filter(Boolean);
    capture.summary[key] = {
      success: part.filter((r) => r.ok).length,
      p95_ms: pct(
        part.map((r) => r.ms),
        0.95,
      ),
      max_ms: Math.max(...part.map((r) => r.ms)),
    };
  }
  const delivery = modelDeliveryMetrics(actors.map(a => a.tag), verdicts, capture.ledger);
  capture.summary.delivery = delivery;
  capture.summary.complete_visible_p95_ms = delivery.verified_stop_visible_ms.p95_ms;
  // The final text may render before the native terminal event. Keep the
  // legacy visible metric alongside the stricter complete-answer measurement.
  capture.summary.complete_confirmed_p95_ms = delivery.verified_stop_confirmed_ms.p95_ms;
  capture.summary.first_visible_p95_ms = delivery.first_visible_ms.p95_ms;
  if (remote) {
    Object.assign(capture.summary, {
      provider: capture.ledger.provider, model: stack.model_id, streams: workerBefore.streams,
      queue_only_p95_ms: delivery.foreground_queue_only_ms.p95_ms,
      recheck_p95_ms: delivery.foreground_recheck_ms.p95_ms,
      upstream_first_text_p95_ms: delivery.foreground_worker_first_text_ms.p95_ms,
      verified_answers: delivery.verified_stop_confirmed_ms.observed,
      rate_limits: {...delivery.rate_limits, browser_http_429: verdicts.filter(r => r.http === 429).length},
      provider_receipts: capture.ledger.actual_provider_receipts,
      background_receipts: Object.values(capture.ledger.per_owner)
        .flatMap(o => o.rows).filter(r => r.provider_receipt && r.background === true).length,
      token_usage: capture.ledger.token_usage, estimated_tokens: capture.ledger.estimated_tokens,
      visible_partial_before_final: verdicts.filter(r => r.visible_partial_before_final).length,
    });
    if (priority) {
      capture.summary.queue_activity = capture.ledger.queue_activity;
      capture.summary.queue_drained = Boolean(drainedSnapshot && waveDrained(drainedSnapshot, capture.ledger));
    }
    if (rf) {
      const owners = Object.values(capture.ledger.per_owner);
      capture.summary.prediction = {
        ...(rfCard && predictionPresentationSummary(delivery)),
        verified_tools: owners.filter(o => o.prediction_verified).length,
        matching_visible_answers: verdicts.filter(r => r.prediction_answer_verified).length,
        recovered_answers: verdicts.filter(r => r.prediction_recovery).length,
        native_http_429: owners.reduce((sum, o) => sum + o.prediction_http_429, 0),
        timings: delivery.prediction_timings,
      };
    }
  }
  if (stack.local_model_queue?.stream_answers) {
    const partials = verdicts.filter(r => r.visible_partial_before_final);
    capture.summary.streaming = {planned: ownerCount, visible_partial_before_final: partials.length,
      all_observed: partials.length === ownerCount};
  }
  capture.summary.seen_rendered_answer = delivery.correct_stop_visible_ms.observed;
  capture.summary.all_verified =
    delivery.verified_stop_confirmed_ms.observed === ownerCount && delivery.first_visible_ms.observed === ownerCount &&
    delivery.foreground_queue_wait_ms.observed === ownerCount && delivery.foreground_worker_ms.observed === ownerCount &&
    capture.ledger.session_tool_calls === (values.workload === "rf" ? ownerCount : 0) &&
    (!priority || (capture.summary.queue_drained && capture.summary.queue_activity.foreground_attempts >= ownerCount)) &&
    (!remote || (delivery.foreground_queue_only_ms.observed === ownerCount &&
      delivery.foreground_recheck_ms.observed === ownerCount && delivery.foreground_worker_first_text_ms.observed === ownerCount &&
      !capture.ledger.states.reserved && !capture.ledger.states.estimated));
  capture.acceptance = modelWaveAcceptance(ownerCount, capture.summary.all_verified, capture.summary.streaming,
    rfCard ? capture.summary.prediction : undefined);
  if (values["cancel-check"]) {
    const tag = capture.cancel.tag;
    const stopped = capture.ledger.per_owner[tag]?.rows.find(
      (r) => r.request_fingerprint === capture.cancel.request_fingerprint,
    );
    const next = Object.entries(capture.ledger.per_owner)
      .filter(([owner]) => owner !== tag)
      .flatMap(([, owner]) => owner.rows)
      .find((r) => r.background === false && r.physical_prefill_epoch_ms);
    const target = verdicts.find((r) => r.tag === tag);
    const neighbor = verdicts.find((r) => r.tag !== tag);
    capture.cancel.physical_release_after_abort_ms =
      stopped?.physical_finish_epoch_ms && capture.cancel.abort_started_epoch_ms
        ? stopped.physical_finish_epoch_ms - capture.cancel.abort_started_epoch_ms
        : null;
    capture.cancel.next_physical_start_after_release_ms =
      next?.physical_prefill_epoch_ms && stopped?.physical_finish_epoch_ms
        ? next.physical_prefill_epoch_ms - stopped.physical_finish_epoch_ms
        : null;
    const passed =
      capture.cancel.abort_http === 200 &&
      stopped?.worker_cancelled &&
      target?.error_category === "aborted" &&
      cancellationTimingVerified(stack.local_model_queue?.streams ?? 1, capture.cancel.physical_release_after_abort_ms,
        capture.cancel.next_physical_start_after_release_ms) &&
      delivery.accounts.find(row => row.tag === neighbor?.tag)?.verified_stop_confirmed_ms != null &&
      !capture.ledger.states.reserved;
    capture.acceptance = { passed: Boolean(passed), check: "cancel_one_executing_and_complete_next" };
  }
  if (!capture.acceptance.passed) process.exitCode = 2;
  capture.status = "measured";
  console.log(JSON.stringify(capture.summary));
} catch (e) {
  capture.status = "failed";
  capture.error = safeErrorKind(e);
  process.exitCode = 1;
} finally {
  capture.ended = new Date().toISOString();
  await save();
  await browser.close();
}
