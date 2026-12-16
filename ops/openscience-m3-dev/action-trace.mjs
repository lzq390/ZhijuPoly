// The isolated test router supplies the trace ID only after normal request authorization.
import { AsyncLocalStorage } from "node:async_hooks";

const traces = new AsyncLocalStorage();

function emit(trace, event) {
  if (trace.finished) return;
  trace.finished = true;
  console.log("NP_CHAT_STAGE " + JSON.stringify({id:trace.id, kind:trace.kind, event,
    start_epoch_ms:trace.epoch, end_epoch_ms:Date.now(), elapsed_ms:performance.now()-trace.start,
    marks:trace.marks, spans:trace.spans}));
}

export function traceChatRequest(c, next) {
  const id = c.req.header("x-nexpoly-native-action-id");
  if (!id || !/^[a-f0-9]{16}$/.test(id)) return next();
  const path = c.req.path.replace(/\/$/, "");
  const method = c.req.method;
  const kind = method === "POST" && path === "/session" ? "create" :
    /^\/session\/ses_[\w-]+\/message$/.test(path) ? (method === "POST" ? "send" : method === "GET" ? "body" : null) : null;
  if (!kind) return next();
  const trace = {id,kind,epoch:Date.now(),start:performance.now(),marks:{},spans:{},finished:false};
  return traces.run(trace, async () => {
    try { return await next(); }
    finally { if (kind !== "send") emit(trace,"response"); }
  });
}

export function actionSpan(name, operation) {
  const trace = traces.getStore();
  if (!trace || trace.finished) return operation();
  const start = performance.now();
  return Promise.resolve(operation()).finally(() => {
    const span = trace.spans[name] ??= {count:0,ms:0};
    span.count++;
    span.ms += performance.now()-start;
  });
}

export function actionMark(name) {
  const trace = traces.getStore();
  if (trace && !trace.finished) trace.marks[name] ??= performance.now()-trace.start;
}

export function userMessagePublished() {
  const trace = traces.getStore();
  if (trace?.kind === "send") emit(trace,"user_event_published");
}
