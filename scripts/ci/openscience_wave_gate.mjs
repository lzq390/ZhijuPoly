// Optional cross-process barrier for the dedicated station's concurrent load drivers.
import { randomUUID } from "node:crypto";
import { link, readFile, unlink, writeFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";

export async function waitForWave(prefix, stage, planned, prepared, timeoutMs = 300000) {
  if (!prefix) return;
  if (!["first", "return", "strict"].includes(stage))
    throw Error("Unexpected station wave stage");
  const base = prefix + "-" + stage;
  const ready = Date.now();
  const temporary = base + "." + randomUUID() + ".tmp";
  await writeFile(
    temporary,
    JSON.stringify({ ready_epoch_ms: ready, planned, prepared }) + "\n",
    { flag: "wx", mode: 0o600 },
  );
  try {
    await link(temporary, base + ".ready.json");
  } finally {
    await unlink(temporary);
  }
  const deadline = ready + timeoutMs;
  while (Date.now() < deadline) {
    let raw;
    try {
      raw = await readFile(base + ".release.json", "utf8");
    } catch (e) {
      if (e.code !== "ENOENT") throw e;
      await sleep(25);
      continue;
    }
    const { start_epoch_ms: start } = JSON.parse(raw);
    if (!Number.isSafeInteger(start) || start < ready || start > deadline)
      throw Error("Invalid station wave timestamp");
    let remaining;
    while ((remaining = start - Date.now()) > 0) await sleep(remaining);
    return {
      ready_epoch_ms: ready,
      planned_epoch_ms: start,
      released_epoch_ms: Date.now(),
      planned,
      prepared,
    };
  }
  throw Error("Station wave was not released");
}
