// Each process reads one account's immutable-for-the-run history as that account's native UID.
import assert from "node:assert/strict"
import { createHash } from "node:crypto"
import { mkdtemp, readFile, readdir, rm, stat } from "node:fs/promises"
import { createInterface } from "node:readline"
import { Layout } from "/app/backend/cli/src/storage/layout"
import { Records as Original } from "/app/backend/cli/src/storage/records"
import { Records as Candidate } from "/app/backend/cli/src/storage/candidate-records"

const account = process.argv[2]
const workspace = "/work/" + account
assert.equal((await stat(workspace)).uid, process.getuid!())
const disk = Layout.create({ records: workspace + "/records", files: workspace + "/files" })
assert.equal(JSON.parse(await readFile(disk.schema, "utf8")).version, 1)

// The native constructor initializes its schema with mkdir, which some read-only NFS
// clients reject even for an existing directory. Keep only this startup I/O in tmpfs.
// Both readers' layout.project/session/index methods still resolve to the real disk.
const scratch = await mkdtemp("/tmp/list-" + account + "-")
try {
  const local = Layout.create({ records: scratch + "/records", files: scratch + "/files" })
  const layout = { ...disk, roots: local.roots, schema: local.schema }
  const original = await Original.create(layout)
  const candidate = await Candidate.create(layout)
  const projects = (await readdir(disk.roots.records + "/projects", { withFileTypes: true }))
    .filter(entry => entry.isDirectory()).sort((a, b) => a.name.localeCompare(b.name))
  const counts = await Promise.all(projects.map(async entry => {
    const items = await readdir(disk.project(entry.name).sessions, { withFileTypes: true }).catch(error => {
      if (error.code === "ENOENT") return []
      throw error
    })
    return { project: entry.name, sessions: items.filter(item => item.isDirectory()).length }
  }))
  assert.ok(counts.length > 0)
  const project = counts.sort((a, b) => b.sessions - a.sessions)[0].project
  console.log("ready")
  for await (const mode of createInterface({ input: process.stdin })) {
    const started = performance.now()
    const rows = []
    if (mode === "original") {
      for (const key of await original.list(["session", project])) rows.push(await original.read(key))
    } else {
      assert.equal(mode, "candidate")
      for await (const row of candidate.sessionValues(project)) rows.push(row)
    }
    const ms = Math.round((performance.now() - started) * 100) / 100
    const digest = createHash("sha256").update(JSON.stringify(rows)).digest("hex")
    console.log(JSON.stringify({ account, ms, count: rows.length, digest }))
  }
} finally {
  await rm(scratch, { recursive: true, force: true })
}
