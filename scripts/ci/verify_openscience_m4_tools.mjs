// Verify a billable prediction submitted through each user's real workspace chat composer.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { open, readFile } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";
import { developmentBrowser, enrolledMembers, retainedBindings } from "./openscience_dev_browser.mjs";
import { composerState, isSingleTestPrompt, newChatComposer, observeChat } from "./openscience_chat_diagnostics.mjs";
import { readPredictionAnswer } from "./openscience_prediction_answer.mjs";
import { capacityRoles, verifyFullSite } from "./openscience_m6_five_browser.mjs";

const { values } = parseArgs({ options: { state: { type: "string" }, output: { type: "string" }, cold: { type: "boolean" }, "check-composer": { type: "boolean" }, "five-round": { type: "string" }, "five-cold-files": { type: "boolean" }, "ten-cold-files": { type: "boolean" }, "twenty-cold-files": { type: "boolean" } } });
const state = resolve(values.state);
const stack = JSON.parse(await readFile(resolve(state, "running.json")));
const modelID = stack.model_id ?? "qwen2.5-7b";
assert.ok(["qwen2.5-7b", "qwen2.5-7b-instruct", "deepseek-v4-flash-agent"].includes(modelID), "Unknown candidate model");
const environment = stack.environment ?? "dev-m1";
assert.ok(["dev-m1", "deploy-m6"].includes(environment) && stack.m4 && stack.gateway_image);
const registry = JSON.parse(await readFile(resolve(stack.registry, "registry.json")));
const members = enrolledMembers(stack), bindings = retainedBindings(stack, registry);
const ten = Boolean(values["ten-cold-files"]);
const five = Boolean(values["five-cold-files"] || values["five-round"]);
const twenty = Boolean(values["twenty-cold-files"]);
const capacity = five || ten || twenty;
const coldFiles = Boolean(values["five-cold-files"] || ten || twenty);
assert.ok([five, ten, twenty].filter(Boolean).length <= 1, "Choose one capacity profile");
assert.equal(five, stack.capacity_five === true, "Five-user tests require their own dedicated site");
assert.equal(ten, stack.capacity_ten === true, "Ten-user tests require their own dedicated site");
assert.equal(twenty, stack.capacity_twenty === true, "Twenty-user tests require their own dedicated site");
if (capacity) {
  assert.ok((coldFiles ? !values["five-round"] : ["1", "2"].includes(values["five-round"])) && values.cold && !values["check-composer"]);
  const [membersActive, port] = twenty ? [20, 19260] : ten ? [10, 19160] : [5, 19060];
  assert.equal(stack.parent, `https://app.capacity${membersActive}-m6.test:${port}`);
  assert.equal(registry.max_active, membersActive);
  assert.equal(modelID, "deepseek-v4-flash-agent");
}
const report = { environment, site: stack.deployment, registry: registry.deployment, started: new Date().toISOString(),
  model_id: modelID, model_image: stack.model_image, gateway_image: stack.gateway_image, accounts: {}, status: "failed" };
if (modelID === "deepseek-v4-flash-agent") {
  assert.match(stack.model_route_sha256, /^[0-9a-f]{64}$/);
  report.model_route_sha256 = stack.model_route_sha256;
}
const directory = "/openscience/files/general";
const property = "Glass transition temperature";
const tool = "capability_gateway_predict_polymer_properties";
const output = await open(resolve(values.output), "wx", 0o600);
const actors = (capacity ? capacityRoles.slice(0, registry.max_active) : ["a", "b"]).map((tag, index) => {
  const username = (environment === "deploy-m6" ? "deploy-user-" : "test-user-") + tag;
  const member = capacity ? members.find(m => m.user_id === registry.candidate_owners[tag].user_id) : members.find(m => m.username === username);
  assert.ok(member, "Missing enrolled test account " + username);
  return { member, tag, smiles: "*" + "C".repeat(index + 2) + "*" };
});
let suite;
let pendingSave = Promise.resolve();
function save() {
  const bytes = Buffer.from(JSON.stringify(report, null, 2) + "\n");
  pendingSave = pendingSave.then(async () => {
    await output.truncate(0);
    await output.write(bytes, 0, bytes.length, 0);
    await output.sync();
  });
  return pendingSave;
}
function ledger(input = {}) {
  return JSON.parse(execFileSync("python3", [fileURLToPath(new URL("openscience_m4_tools_ledger.py", import.meta.url))], {
    input: JSON.stringify({ pg: stack.pg, deployment: stack.deployment, environment, members, state, ...input }), encoding: "utf8", timeout: 65000,
  }));
}
async function read(actor, path, expected = 200) {
  const result = await actor.frame.evaluate(async ({ path, directory }) => {
    const url = new URL("/openscience-api" + path, location.origin);
    url.searchParams.set("directory", directory);
    const response = await fetch(url, { redirect: "error", signal: AbortSignal.timeout(12000) });
    return { status: response.status, body: await response.json() };
  }, { path, directory });
  if (result.status !== expected) throw Object.assign(new Error(path + " HTTP " + result.status + " " + (result.body?.error ?? result.body?.reason ?? "")), { status: result.status });
  return result.body;
}
async function prepare(actor) {
  actor.ctx = await suite.device();
  actor.page = await suite.app(actor.ctx);
  actor.network = observeChat(actor.page, stack.agent);
  actor.page.on("request", req => {
    if (req.method() === "POST" && req.url() === stack.parent + "/api/v1/openscience/workspace-ticket")
      actor.ticket ??= performance.now();
  });
}
async function login(actor) {
  actor.identity = await suite.login(actor.page, actor.member.username, actor.tag);
  assert.equal(actor.identity.user_id, actor.member.user_id);
  actor.frame = await suite.workbench(actor.page);
  const deadline = Date.now() + (stack.startup_timeout_seconds ?? 50) * 1000;
  for (;;) {
    try {
      assert.equal((await read(actor, "/global/health")).healthy, true);
      break;
    } catch (error) {
      if (error.status !== 503 || Date.now() > deadline) throw error;
      await sleep(350);
    }
  }
  actor.ready = performance.now();
  assert.ok(actor.ticket && actor.ticket <= actor.ready);
  report.accounts[actor.tag] = { owner: actor.identity.user_id, login_sha256: createHash("sha256").update(actor.identity.session_id).digest("hex"), ticket_to_health_ms: Math.round(actor.ready - actor.ticket) };
  if (capacity) Object.assign(report.accounts[actor.tag], {ticket_epoch_ms: Math.round(performance.timeOrigin + actor.ticket), healthy_epoch_ms: Math.round(performance.timeOrigin + actor.ready)});
}

async function predict(actor) {
  const { page, frame, smiles } = actor;
  const before = new Set((await read(actor, "/session")).map(s => s.id));
  const { id: expectedSession, editor } = await newChatComposer(page, frame, stack.agent);
  const prompt = 'Use the polymer property prediction tool exactly once for polymer SMILES "' + smiles
    + '". Request only "Glass transition temperature". Report its value in degrees Celsius, exactly or rounded to two decimal places.';
  await editor.fill(prompt, { timeout: 25000 });
  assert.equal((await editor.innerText()).trim(), prompt);
  const submit = editor.locator("xpath=ancestor::form").locator('button[type="submit"]');
  assert.ok(await submit.isEnabled(), "The chat composer cannot submit this message");
  const chat = request => request.method() === "POST" && new URL(request.url()).origin === stack.agent
    && /\/openscience-api\/session\/ses_[a-zA-Z0-9_-]+\/(prompt_async|message)$/.test(new URL(request.url()).pathname);
  let forwarded = 0;
  let confirmInterception;
  const intercepted = new Promise(resolve => { confirmInterception = resolve; });
  await actor.ctx.route("**/openscience-api/session/**", async route => {
    const request = route.request();
    if (!chat(request)) return route.fallback();
    const target = new URL(request.url()).pathname.split("/").at(-2);
    let body;
    try { body = request.postDataJSON(); } catch { return route.abort("blockedbyclient"); }
    if (target !== expectedSession || before.has(target) || forwarded || !isSingleTestPrompt(body, prompt, modelID))
      return route.abort("blockedbyclient");
    if (values["check-composer"]) {
      await route.abort("blockedbyclient");
      confirmInterception();
      return;
    }
    forwarded++;
    return route.fallback();
  });
  let submissions = 0;
  page.on("request", request => { if (chat(request)) submissions++; });
  const evidence = report.accounts[actor.tag];
  evidence.before_submit = await composerState(frame);
  if (five) {
    evidence.submit_intent_epoch_ms = Date.now();
    await save();
  }
  const [request] = await Promise.all([
    page.waitForRequest(chat, { timeout: 30000 }),
    submit.click(),
  ]);
  const session = new URL(request.url()).pathname.split("/").at(-2), body = request.postDataJSON();
  Object.assign(evidence, { session, model: body.model, prompt_submitted_through_ui: true, smiles });
  await save();
  assert.equal(session, expectedSession, "The form submitted to another session");
  assert.ok(!before.has(session), "Expected a fresh conversation");
  assert.ok(isSingleTestPrompt(body, prompt, modelID), "The composer did not submit only the authorized test prompt");
  assert.equal(body.model?.modelID, modelID);
  assert.ok(["m4local", "m4local-responses"].includes(body.model.providerID));
  if (values["check-composer"]) {
    await intercepted;
    assert.equal(submissions, 1);
    assert.equal(forwarded, 0);
    Object.assign(evidence, { intercepted_before_upstream: true, submissions, network: actor.network });
    return { session };
  }
  const deadline = Date.now() + 12 * 60_000;
  let messages, turn, part, finalText, finish, idleSince;
  while (Date.now() < deadline) {
    messages = await read(actor, "/session/" + session + "/message");
    turn = messages.find(m => m.info.role === "user" && m.parts.some(p => p.type === "text" && p.text.trim() === prompt));
    if (five && !turn) {
      const denied = actor.network.find(e => e.method === "POST" && e.http >= 400 &&
        ["/session/:id/prompt_async", "/session/:id/message"].includes(e.path));
      if (denied) throw Error("Workspace rejected the submitted turn: HTTP " + denied.http + " " + (denied.error ?? ""));
    }
    if (turn) {
      const assistants = messages.filter(m => m.info.role === "assistant" && m.info.parentID === turn.info.id);
      assert.ok(assistants.every(m => !m.info.error && m.info.modelID === modelID && m.info.providerID === body.model.providerID),
        "Prediction used an unexpected model, provider or failed model request");
      const tools = assistants.flatMap(m => m.parts.filter(p => p.type === "tool"));
      if (five && assistants.some(m => m.parts.some(p => p.type === "tool" || (p.type === "text" && p.text?.trim()))))
        evidence.first_observed_assistant_part_ms ??= Date.now() - evidence.submit_intent_epoch_ms;
      assert.ok(tools.length <= 1 && tools.every(p => p.tool === tool && p.state.status !== "error"),
        "Expected at most one successful polymer property prediction");
      part = tools[0];
      const last = assistants.at(-1);
      finish = last?.info.finish;
      finalText = last?.parts.filter(p => p.type === "text" && !p.synthetic).map(p => p.text).join("\n").trim();
      if (five && finalText) evidence.first_observed_text_ms ??= Date.now() - evidence.submit_intent_epoch_ms;
      if (five && part?.state.time?.end) {
        evidence.tool_start_epoch_ms = part.state.time.start;
        evidence.tool_end_epoch_ms = part.state.time.end;
      }
      const status = (await read(actor, "/session/status"))[session];
      if (last?.info.time?.completed && (!status || status.type === "idle")) {
        if (part?.state.status === "completed" && finalText) break;
        idleSince ??= Date.now();
        assert.ok(Date.now() - idleSince < 4000, "Chat finished without a completed prediction and final response");
      } else idleSince = undefined;
    }
    await sleep(1250);
  }
  assert.equal(forwarded, 1);
  assert.equal(submissions, 1, "Expected a single UI prompt");
  assert.ok(turn && finalText && part?.state.status === "completed" && Date.now() < deadline, "Prediction turn timed out");
  assert.equal(messages.filter(m => m.info.role === "user").length, 1);
  assert.equal(part.state.input.smiles, smiles);
  assert.deepEqual(part.state.input.properties, [property]);
  const assistants = messages.filter(m => m.info.role === "assistant" && m.info.parentID === turn.info.id);
  const last = assistants.at(-1);
  const recoveredParts = last.parts.filter(p => p.type === "text" && p.metadata?.nexpolyPredictionRecovery);
  let recoveredRequest;
  if (recoveredParts.length) {
    assert.equal(recoveredParts.length, 1);
    const [answer] = recoveredParts;
    const recovery = answer.metadata.nexpolyPredictionRecovery;
    assert.ok(!answer.synthetic && !answer.ignored && answer.text.trim() === finalText && finish === "stop");
    assert.equal(recovery.source, "saved_native_prediction");
    assert.equal(recovery.reason, "upstream_unavailable");
    assert.equal(recovery.toolMessageID, part.messageID);
    assert.equal(recovery.toolMessageID, assistants.at(-2)?.info.id);
    assert.equal(recovery.callID, part.callID);
    assert.match(recovery.modelRequestID, /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i);
    recoveredRequest = recovery.modelRequestID;
    evidence.prediction_recovery = recovery;
  }
  const result = JSON.parse(part.state.output);
  const value = result.predictions[property];
  assert.equal(result.units[property], "°C", "Unexpected native prediction unit");
  Object.assign(evidence, { turn: turn.info.id, call: part.callID, tg_c: value, finish_reason: finish, submissions });
  await save();
  const rendered = frame.locator('[data-message-id="' + turn.info.id + '"] [data-slot="session-turn-markdown"]').last();
  await rendered.waitFor({ state: "visible", timeout: 20000 });
  const visibleText = await rendered.innerText();
  if (five) {
    Object.assign(evidence, {stored_answer:finalText, visible_answer:visibleText, completed_epoch_ms:Date.now()});
    await save();
  }
  try {
    const answer = readPredictionAnswer(finalText, value, finish, smiles);
    const visible = readPredictionAnswer(visibleText, value, finish, smiles);
    assert.equal(visible.value, answer.value, "The visible temperature differs from the assistant answer");
    Object.assign(evidence, { rendered_value: visible.value, assistant_value: answer.value,
      answer_precision: answer.precision, rendered_result: true });
  } catch (error) {
    if (!five) throw error;
    evidence.answer_error = error.message;
  }
  await save();
  return { owner: actor.identity.user_id, login: actor.identity.session_id, session, turn: turn.info.id, call: part.callID,
    tg_c: value, ...(recoveredRequest && { recovered_model_request: recoveredRequest }) };
}

try {
  const baseline = coldFiles ? ledger({cold_file_probe:true}) : ledger();
  report.baseline = baseline;
  if (values.cold) {
    assert.equal(registry.capacity.workspace_memory_mib, capacity ? registry.max_active * 2144 : 4288);
    for (const binding of Object.values(bindings)) {
      const holders = execFileSync("docker", ["ps", "-aq", "--filter", "volume=" + binding.volume], { encoding: "utf8" }).trim();
      assert.equal(holders, "", "Expected zero existing workspace containers");
    }
  }
  suite = await developmentBrowser(state, stack);
  report.browser = suite.browser.version();
  await Promise.all(actors.map(prepare));
  const logins = await Promise.allSettled(actors.map(login));
  for (const result of logins) if (result.status === "rejected") throw result.reason;
  if (values.cold) {
    const pair = Math.max(...actors.map(a => a.ready)) - Math.min(...actors.map(a => a.ticket));
    if (capacity) report.first_ticket_to_all_healthy_ms = Math.round(pair);
    else report.first_ticket_to_both_healthy_ms = Math.round(pair);
    report.cold_handoffs_overlapped = Math.max(...actors.map(a => a.ticket)) < Math.min(...actors.map(a => a.ready));
    assert.ok(report.cold_handoffs_overlapped, "The cold handoffs did not overlap");
    if (!capacity) assert.ok(pair <= 30000, "Dual cold handoff missed its 30-second budget");
  }
  await save();
  const calls = [];
  if (capacity) {
    const controlOwner = registry.candidate_owners[capacityRoles[actors.length]].user_id;
    const control = members.find(m => m.user_id === controlOwner);
    report.saturation = await verifyFullSite(suite, stack, registry, control, actors);
    await save();
    if (values["five-round"] === "2") {
      const prior = JSON.parse(await readFile(resolve(dirname(values.output), "round-1-browser.json")));
      assert.equal(prior.site, stack.deployment);
      assert.equal(prior.registry, registry.deployment);
      report.prior_round_reads = {};
      for (const actor of actors) {
        const account = prior.accounts[actor.tag];
        assert.equal(account.owner, actor.identity.user_id);
        const own = await read(actor, "/session/" + account.session + "/message");
        const readback = {};
        if (typeof account.stored_answer === "string" && account.stored_answer.trim()) {
          const text = own.filter(m => m.info.role === "assistant" && m.info.parentID === account.turn)
            .map(m => m.parts.filter(p => p.type === "text" && !p.synthetic).map(p => p.text).join("\n").trim());
          assert.ok(text.includes(account.stored_answer), "Prior answer did not survive recycling");
          readback.own_answer_matches = true;
        } else {
          assert.ok(prior.status === "failed" && account.prediction_error && account.prompt_submitted_through_ui);
          const ownTurn = own.filter(m => m.info.role === "user" && m.parts.some(p =>
            p.type === "text" && p.text.includes('polymer SMILES "' + actor.smiles + '"')));
          assert.equal(ownTurn.length, 1, "The previously failed prediction turn did not survive recycling");
          readback.prior_failed_turn_present = true;
        }
        let denied = 0;
        for (const other of actors.filter(a => a !== actor)) {
          await read(actor, "/session/" + prior.accounts[other.tag].session, 404);
          denied++;
        }
        report.prior_round_reads[actor.tag] = {...readback, foreign_denied:denied};
      }
      await save();
    }
    // Keep all five workspaces online. Exercise paced and simultaneous submissions
    // separately against the same, unchanged model service concurrency limit.
    const groups = values["five-round"] === "1" ? [actors.slice(0, 3), actors.slice(3)] : [actors];
    const failures = [];
    for (const group of coldFiles ? [] : groups) {
      const outcomes = await Promise.allSettled(group.map(predict));
      outcomes.forEach((outcome, i) => {
        if (outcome.status === "fulfilled") calls.push(outcome.value);
        else {
          const failure = String(outcome.reason.message).slice(0, 400);
          report.accounts[group[i].tag].prediction_error = failure;
          failures.push(group[i].tag);
        }
      });
    }
    if (!coldFiles) report.ledger = ledger({baseline, calls});
    for (const actor of actors) {
      for (const call of calls) if (call.owner !== actor.identity.user_id)
        await read(actor, "/session/" + call.session, 404);
    }
    report.verified_foreign_reads = calls.length * (actors.length - 1);
    assert.equal(failures.length, 0, "Prediction acceptance failed for " + failures.join(", "));
    if (!coldFiles) assert.ok(actors.every(a => report.accounts[a.tag].rendered_result), "A prediction answer did not match its tool result");
    assert.equal(report.saturation.simultaneous_private_read_writes, actors.length,
      "One or more admitted accounts could not write and read their private file during overload");
  } else {
    for (const actor of actors) calls.push(await predict(actor));
    for (const [i, actor] of actors.entries()) await read(actor, "/session/" + calls[1 - i].session, 404);
  }
  if (coldFiles) {
    report.final_activity = ledger({cold_file_probe:true});
    assert.deepEqual(report.final_activity, baseline, "A cold file probe produced model, native or quota activity");
    assert.ok(Object.values(report.accounts).every(a => a.ticket_to_health_ms <= 30000),
      "A cold login exceeded the 30-second readiness objective");
    report.status = "cold_files_passed";
  } else if (values["check-composer"]) {
    report.interception = ledger({ baseline, empty_sessions: calls.map(call => call.session) });
    report.status = "composer_checked";
  } else {
    assert.notEqual(calls[0].tg_c, calls[1].tg_c);
    if (!five) report.ledger = ledger({ baseline, calls });
    report.status = "passed";
  }
} catch (error) {
  for (const actor of actors) if (actor.frame) {
    const account = report.accounts[actor.tag] ??= {};
    account.network = actor.network;
    account.after_failure = await composerState(actor.frame).catch(() => null);
  }
  report.error = String(error.message).split("\n").slice(0, 3).join("\n");
  throw error;
} finally {
  try {
    for (const actor of actors) if (actor.identity) await suite.logout(actor.page, actor.member.username);
  } catch (error) {
    report.status = "failed";
    report.logout_error = error.message;
    throw error;
  } finally {
    if (capacity) {
      for (const actor of actors) {
        const account = report.accounts[actor.tag];
        if (account && actor.network) account.network = actor.network;
      }
    }
    if (suite) await suite.browser.close();
    report.ended = new Date().toISOString();
    await save();
    await output.close();
  }
}
console.log(report.status);
