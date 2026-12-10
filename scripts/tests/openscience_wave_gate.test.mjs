import test from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { waitForWave } from "../ci/openscience_wave_gate.mjs";

test("a prepared wave releases at the controller's timestamp and refuses stale or duplicate starts", async () => {
  const dir = await mkdtemp(join(tmpdir(), "station-wave-")),
    prefix = join(dir, "r1");
  try {
    const waiting = waitForWave(prefix, "first", 20, 20);
    let ready;
    for (let i = 0; i < 60 && !ready; i++) {
      try {
        ready = JSON.parse(
          await readFile(prefix + "-first.ready.json", "utf8"),
        );
      } catch {
        await sleep(5);
      }
    }
    assert.equal(ready.prepared, 20);
    const start = Date.now() + 80;
    await writeFile(
      prefix + "-first.release.json",
      JSON.stringify({ start_epoch_ms: start }),
    );
    assert.ok((await waiting).released_epoch_ms >= start);
    await assert.rejects(waitForWave(prefix, "first", 20, 20), {
      code: "EEXIST",
    });
    await writeFile(
      prefix + "-return.release.json",
      JSON.stringify({ start_epoch_ms: ready.ready_epoch_ms - 1 }),
    );
    await assert.rejects(
      waitForWave(prefix, "return", 20, 20),
      /Invalid station wave timestamp/,
    );
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
