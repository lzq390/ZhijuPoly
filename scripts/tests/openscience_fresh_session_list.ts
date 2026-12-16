// Run with the pinned workspace's Bun. Bind the candidate records.ts next to the original as candidate-records.ts.
import assert from "node:assert/strict"
import { mkdtemp, mkdir, rename, rm, stat, utimes, writeFile } from "node:fs/promises"
import { tmpdir } from "node:os"
import path from "node:path"
import { Layout } from "/app/backend/cli/src/storage/layout"
import { Records as Original } from "/app/backend/cli/src/storage/records"
import { Records as Candidate } from "/app/backend/cli/src/storage/candidate-records"
import { Lock } from "/app/backend/cli/src/util/lock"

const root = await mkdtemp(path.join(tmpdir(), "fresh-session-list-"))
try {
  const layout = Layout.create({ records: path.join(root, "records"), files: path.join(root, "files") })
  const source = await Original.create(layout), candidate = await Candidate.create(layout)
  const key = (id: string, project = "alpha") => ["session", project, id]
  const rows = (project = "alpha") => Array.fromAsync(candidate.sessionValues(project))
  async function match() {
    const expected = []
    for (const entry of await source.list(["session", "alpha"])) expected.push(await source.read(entry))
    assert.deepEqual(await rows(), expected)
  }
  for (const id of ["b", "a", "c", "d", "e"]) await source.write(key(id), { id, title: id })
  await mkdir(layout.session("alpha", "placeholder").root)
  await match()
  const target = layout.session("alpha", "a").info
  const sameTime = new Date("2020-01-01T00:00:00Z")
  const inode = (await stat(target, { bigint: true })).ino
  for (const title of ["first", "later"]) {
    await writeFile(target, JSON.stringify({ id: "a", title }))
    await utimes(target, sameTime, sameTime)
    const fingerprint = await stat(target, { bigint: true })
    assert.equal(fingerprint.ino, inode)
    assert.equal(fingerprint.mtimeMs, BigInt(sameTime.getTime()))
    assert.deepEqual((await rows())[0], { id: "a", title })
  }
  await writeFile(target + ".tmp", JSON.stringify({ id: "a", title: "moved" }))
  await rename(target + ".tmp", target)
  await match()
  const writeLock = await Lock.write(target)
  let finished = false
  const blockedList = rows().then(items => { finished = true; return items })
  try {
    await new Promise(resolve => setTimeout(resolve, 25))
    assert.equal(finished, false, "a list read must wait for the active writer")
    await writeFile(target, JSON.stringify({ id: "a", title: "lock-committed" }))
  } finally {
    writeLock[Symbol.dispose]()
  }
  assert.deepEqual((await blockedList)[0], { id: "a", title: "lock-committed" })
  await source.update<{ title: string }>(key("a"), s => { s.title = "updated" })
  const overlapping = Array.from({ length: 8 }, () => rows())
  await source.update<{ title: string }>(key("a"), s => { s.title = "concurrent" })
  await Promise.all(overlapping)
  await match()
  await source.write(key("b", "beta"), { id: "b", title: "other project" })
  assert.deepEqual(await rows("beta"), [{ id: "b", title: "other project" }])
  await source.remove(key("c"))
  await match()
  await source.write(key("c"), { id: "c", title: "created-again" })
  assert.deepEqual((await rows())[1], { id: "c", title: "created-again" })
  // A malformed later entry cannot fail a query that already stopped at its limit.
  await writeFile(layout.session("alpha", "d").info, "{")
  for await (const first of candidate.sessionValues<{ id: string }>("alpha")) {
    assert.equal(first.id, "a")
    break
  }
  await assert.rejects(rows, SyntaxError)
  await rename(layout.roots.records, path.join(root, "previous-generation"))
  const newVolume = await Original.create(layout)
  await newVolume.write(key("fresh"), { id: "fresh" })
  assert.deepEqual(await rows(), [{ id: "fresh" }])
  console.log("Immutable workspace records compatibility passed")
} finally {
  await rm(root, { recursive: true, force: true })
}
