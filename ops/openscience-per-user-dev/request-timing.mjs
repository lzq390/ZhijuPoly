// Only fixed measurement names and numeric durations cross either HTTP boundary.
const authority = [
  "authority_total", "worker_wait", "session_lookup", "schema_ready", "auth_connect", "grant_login", "grant_binding",
  "member_connect", "member_commit", "member_tier", "member_expiry", "handoff_cleanup", "handoff_insert",
  "handoff_lookup", "handoff_consume", "handoff_recheck", "auth_commit",
  "admission_total", "admission_work", "admission_connect", "admission_schema", "admission_tier", "admission_commit",
  "admission_batch_wait", "admission_batch_fallback",
]
const router = ["router_total", "redeem", "final_recheck", "attach", "validate_wait", "validate_cached",
  "validate_join", "validate_call", "transport_check", "write_admission", "upstream_headers"]
const known = new Set([...authority, ...router, ...authority.map(k => "redeem_" + k), ...authority.map(k => "validate_" + k)])

export function readDurations(header, authorityOnly = false) {
  const result = {}
  for (const part of (header || "").slice(0, 8192).split(",")) {
    const match = /^\s*([a-z_]+)\s*;\s*dur=(\d+(?:\.\d+)?)\s*$/.exec(part)
    if (match && (authorityOnly ? authority.includes(match[1]) : known.has(match[1])) && Number(match[2]) <= 1200000)
      result[match[1]] = Number(match[2])
  }
  return result
}

export function addDuration(timing, name, elapsed) {
  if (timing) timing.durations[name] = (timing.durations[name] || 0) + elapsed
}
export async function timeOperation(timing, name, operation) {
  if (!timing) return operation()
  const start = performance.now()
  try { return await operation() }
  finally { addDuration(timing, name, performance.now() - start) }
}
export function sendTimings(res) {
  const timing = res.workspaceTiming
  if (!timing) return
  timing.durations.router_total = performance.now() - timing.start
  res.setHeader("Server-Timing", Object.entries(timing.durations)
    .map(([name, duration]) => name + ";dur=" + duration.toFixed(2)).join(", "))
  res.setHeader("X-Nexpoly-Timing-Id", timing.id)
}
