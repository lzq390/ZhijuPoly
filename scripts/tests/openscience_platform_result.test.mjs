import test from "node:test";
import assert from "node:assert/strict";
import { safeErrorKind, verifyOverviewSources } from "../ci/openscience_platform_result.mjs";

test("a failed source in an otherwise published member overview fails validation", () => {
  const tasks = Object.fromEntries(["monomerMd","monomerDft","polymerMd","polymerizationBatch"].map(k=>[k,{items:[]}]));
  const data = {structures:{items:[]},tasks,summary:{daily:[]},recent:{items:[]},knowledge:{sources:[{ready:true,total:12}]}};
  verifyOverviewSources(data);
  data.tasks.polymerMd = null;
  assert.throws(()=>verifyOverviewSources(data));
  assert.equal(safeErrorKind(new Error("private assertion payload")), "operation_failed");
});
