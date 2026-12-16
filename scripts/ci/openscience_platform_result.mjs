import assert from "node:assert/strict";

export function verifyOverviewSources(data) {
  assert.ok(Array.isArray(data?.structures?.items), "Missing overview structures");
  for (const key of ["monomerMd", "monomerDft", "polymerMd", "polymerizationBatch"])
    assert.ok(Array.isArray(data?.tasks?.[key]?.items), "Missing overview task source: " + key);
  assert.ok(Array.isArray(data?.summary?.daily) && Array.isArray(data?.recent?.items), "Missing overview activity");
  assert.ok(Array.isArray(data?.knowledge?.sources) &&
    data.knowledge.sources.some(s => s.ready === true && s.total > 0), "Missing ready knowledge source");
}

// Browser and API failures can embed request URLs, locator text and assertion values.
export function safeErrorKind(err) {
  if (err?.code === "ERR_ASSERTION") return "assertion_failed";
  if (err?.name === "TimeoutError") return "timeout";
  return "operation_failed";
}
