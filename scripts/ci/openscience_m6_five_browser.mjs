import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";

export const capacityRoles = [..."abcdefghijklmnopqrstu"];

// The control account is enrolled so that it reaches capacity admission.
// It must never get a workspace while the measured users are online.
function residentBackends(registry) {
  const args = ["ps", "--no-trunc", "--filter", "label=org.nexpoly.m1.deployment=" + registry.deployment,
    "--filter", "label=org.nexpoly.m1.role=backend", "--format", '{{.ID}} {{.Label "org.nexpoly.m1.workspace"}}'];
  return execFileSync("docker", args, {encoding:"utf8", timeout:10000}).trim().split("\n").sort();
}

export async function verifyFullSite(suite, stack, registry, control, actors) {
  const before = residentBackends(registry);
  assert.deepEqual(before.map(row => row.split(" ")[1]).sort(),
    actors.map(a => registry.candidate_owners[a.tag].workspace).sort());
  const ctx = await suite.device();
  try {
    const page = await suite.app(ctx);
    await page.evaluate(origin => {
      window.addEventListener("message", event => {
        if (event.origin === origin && event.data?.type === "nexpoly:openscience:error")
          window.capacityRefusal = event.data.reason;
      });
    }, stack.agent);
    const id = await suite.login(page, control.username, capacityRoles[actors.length]);
    assert.equal(id.user_id, control.user_id);
    await page.waitForFunction(() => typeof window.capacityRefusal === "string", null, {timeout: 90000});
    const reason = await page.evaluate(() => window.capacityRefusal);
    assert.equal(reason, "workspace_capacity");
    assert.deepEqual(residentBackends(registry), before, "A running account was replaced on overflow");

    // All accounts write the same path with different content through their own
    // authenticated workspace frames. Verify after all writes have finished.
    const name = "capacity-" + crypto.randomUUID() + ".txt";
    async function file(actor, method) {
      const content = name + "-" + actor.tag;
      const started = performance.now();
      const response = await actor.frame.evaluate(async ({method, name, content}) => {
        const directory = "/openscience/files/general";
        const query = new URLSearchParams({directory});
        const headers = {"x-openscience-directory": directory};
        const options = {method, headers};
        if (method === "GET") query.set("path", name);
        else {
          headers["Content-Type"] = "application/json";
          options.body = JSON.stringify({path: name, content});
        }
        const r = await fetch("/openscience-api/file/content?" + query, options);
        return {status:r.status, value:await r.json()};
      }, {method, name, content});
      const reason = response.value?.error;
      if (method === "GET" && response.status === 200)
        assert.equal(response.value.content, content, "Unexpected content at the private file path");
      return {status:response.status, elapsed_ms:Math.round(performance.now() - started),
        ...(typeof reason === "string" && {reason:reason.slice(0,100)})};
    }
    const writes = await Promise.all(actors.map(a => file(a, "PUT")));
    const checks = {};
    for (const [i,a] of actors.entries()) {
      checks[a.tag] = {write:writes[i]};
      if (writes[i].status === 200) checks[a.tag].read = await file(a, "GET");
      const health = await a.frame.evaluate(async () => {
        const r = await fetch("/openscience-api/global/health?directory=/openscience/files/general");
        return {status:r.status, healthy:(await r.json()).healthy === true};
      });
      checks[a.tag].health = health;
    }
    await suite.logout(page, control.username);
    assert.deepEqual(residentBackends(registry), before);
    return {control:control.user_id, reason, retained_residents:before.length, files:checks,
      simultaneous_private_read_writes:Object.values(checks).filter(c => c.read?.status === 200 && c.health.healthy).length};
  } finally {
    await ctx.close();
  }
}
