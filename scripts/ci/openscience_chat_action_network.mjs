import { readDurations } from "../../ops/openscience-per-user-dev/request-timing.mjs";

// Retain only action-related paths and timing data. Never record private request/response bodies or cookies.
export function observeActionNetwork(context, origin) {
  const entries = new Map();
  context.on("request", request => {
    const url = new URL(request.url());
    if (url.origin !== origin) return;
    const match = /^\/openscience-api\/session(?:\/(ses_[\w-]+)(?:\/(message|diff|todo|children))?)?$/.exec(url.pathname);
    if (!match || !["GET","POST"].includes(request.method())) return;
    if (!match[1] && request.method() !== "POST") return;
    entries.set(request,{method:request.method(), session:match[1], route:match[1] ? (match[2] ?? "session") : "create",
      observed_epoch_ms:performance.timeOrigin+performance.now()});
  });
  context.on("response", response => {
    const entry = entries.get(response.request());
    if (!entry) return;
    entry.http = response.status();
    const headers = response.headers();
    entry.trace_id = headers["x-nexpoly-timing-id"] ?? null;
    entry.router_ms = readDurations(headers["server-timing"]);
  });
  return (oldID, newID, since, matchesOld) => {
    const rows=[];
    for (const [request,entry] of entries) {
      const timing = request.timing();
      const start = timing.startTime > 0 ? timing.startTime : entry.observed_epoch_ms;
      if (start < since-1 || (entry.session && entry.session !== oldID && entry.session !== newID)) continue;
      const {session,observed_epoch_ms,...data} = entry;
      const epoch = part => timing[part] >= 0 ? +(start+timing[part]).toFixed(3) : null;
      rows.push({...data, target:session === oldID ? "old" : session === newID ? "new" : "created",
        start_epoch_ms:start, wire_epoch_ms:epoch("requestStart"), headers_epoch_ms:epoch("responseStart"),
        end_epoch_ms:epoch("responseEnd"), failed:!!request.failure(),
        ...(session === oldID && entry.route === "message" && {matched_reply:matchesOld(request)})});
    }
    return rows;
  };
}
