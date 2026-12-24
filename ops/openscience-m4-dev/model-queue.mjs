// One in-memory queue belongs to one station router. No prompt or credential is stored here.
const refused = (status, message) => Object.assign(new Error(message), { status });

export function localModelQueue(maxOwners, capacity = 1, perOwner = 1,
                                { backgroundDelayMs = 0, capacityPollMs = 250, isolatedTg = false } = {}) {
  if (!Number.isInteger(maxOwners) || maxOwners < 1 || ![1, 2].includes(perOwner))
    throw Error("Invalid local model capacity");
  if (!Number.isSafeInteger(backgroundDelayMs) || backgroundDelayMs < 0 || backgroundDelayMs > 60000)
    throw Error("Invalid background delay");
  if (!Number.isSafeInteger(capacityPollMs) || capacityPollMs < 10 || capacityPollMs > 60000)
    throw Error("Invalid capacity poll interval");
  const dynamic = typeof capacity === "function";
  if (isolatedTg && (dynamic || perOwner !== 1 || ![2,20].includes(maxOwners) ||
      capacity !== (maxOwners === 2 ? 1 : 2))) throw Error("Invalid offline model queue");
  function streamLimit() {
    const limit = typeof capacity === "function" ? capacity() : capacity;
    if (!Number.isInteger(limit) || limit < 1 || limit > maxOwners * perOwner)
      throw Error("Invalid local model capacity");
    return limit;
  }
  const owners = new Map(),
    requests = new Set();
  let slots = streamLimit(),
    active = 0,
    activeBackground = 0,
    foregroundRun = 0,
    poll;

  // Read the tier before every dispatch, not only when a request arrives. An
  // unreadable tier admits nothing until it recovers; running streams go on.
  function refresh() {
    if (!dynamic) return true;
    try {
      slots = streamLimit();
      return true;
    } catch {
      return false;
    }
  }

  // While work waits, a bounded timer applies a higher or recovered tier
  // without waiting for a new request or a finished stream. It stops once
  // nothing waits.
  function watch() {
    if (!dynamic || poll || ![...owners.values()].some(state => state.waiting.length)) return;
    poll = setTimeout(() => {
      poll = undefined;
      dispatch();
    }, capacityPollMs).unref();
  }

  function available(background) {
    if (background && backgroundDelayMs) {
      // At 30 streams, reserve 20 for answers. Smaller tiers let titles
      // borrow a bounded share after the initial burst of submissions.
      const limit = slots > maxOwners ? slots - maxOwners : Math.max(1, Math.floor(slots / 4));
      if (activeBackground >= limit) return;
    }
    for (const [owner, state] of owners) {
      if (state.active.size >= perOwner) continue;
      // Two titles must not occupy both of a remote owner's streams.
      if (background && [...state.active].some(job => job.background)) continue;
      const index = state.waiting.findIndex((job) => job.background === background && !job.deferred);
      if (index !== -1) return [owner, state, index];
    }
  }

  function dispatch() {
    // After a lower tier, no stream starts until fewer than the new limit are active.
    const usable = refresh();
    while (usable && active < slots) {
      const selected = (foregroundRun >= maxOwners && available(true)) || available(false) || available(true);
      if (!selected) break;
      const [owner, state, index] = selected;
      const [job] = state.waiting.splice(index, 1);
      job.clear();
      if (job.signal.aborted || Date.now() >= job.expires) {
        requests.delete(job.id);
        if (!state.active.size && !state.waiting.length) owners.delete(owner);
        job.reject(refused(401, "model_queue_expired"));
        continue;
      }
      owners.delete(owner);
      owners.set(owner, state);
      state.active.add(job);
      active++;
      if (job.background) activeBackground++;
      foregroundRun = job.background ? 0 : Math.min(maxOwners, foregroundRun + 1);
      job.resolve(grant(owner, state, job));
    }
    watch();
  }

  function grant(owner, state, job) {
    let finished = false;
    function leave() {
      finished = true;
      active--;
      if (job.background) activeBackground--;
      state.active.delete(job);
    }
    function release() {
      if (finished) return;
      leave();
      requests.delete(job.id);
      owners.delete(owner);
      if (state.active.size || state.waiting.length) owners.set(owner, state);
      dispatch();
    }
    // Give back the shared stream alone. The call keeps its request ID, its
    // place within the owner's limit and its turn ahead of the owner's later
    // work, and may run again after delayMs. Cancellation or expiry while it
    // waits removes it like any waiting call.
    release.requeue = delayMs => {
      if (finished) throw Error("Model queue job already released");
      if (job.signal.aborted || Date.now() >= job.expires) {
        release();
        return Promise.reject(refused(401, "model_queue_expired"));
      }
      leave();
      return wait(owner, state, job, delayMs);
    };
    return release;
  }

  function wait(owner, state, job, delayMs) {
    return new Promise((resolve, reject) => {
      let wake;
      job.resolve = resolve;
      job.reject = reject;
      job.deferred = delayMs > 0;
      if (job.deferred)
        wake = setTimeout(() => {
          job.deferred = false;
          dispatch();
        }, delayMs).unref();
      const timer = setTimeout(cancel, job.expires - Date.now()).unref();
      function cancel() {
        const index = state.waiting.indexOf(job);
        if (index === -1) return;
        state.waiting.splice(index, 1);
        requests.delete(job.id);
        if (!state.active.size && !state.waiting.length) owners.delete(owner);
        job.clear();
        reject(refused(401, "model_queue_expired"));
      }
      job.clear = () => {
        clearTimeout(wake);
        clearTimeout(timer);
        job.signal.removeEventListener("abort", cancel);
      };
      job.signal.addEventListener("abort", cancel, { once: true });
      // Two streams may be refused in either order. Keep the owner's original
      // arrival order across retries. available() still filters by priority and backoff.
      state.waiting.push(job);
      state.waiting.sort((a, b) => a.order - b.order);
      dispatch();
    });
  }

  function acquire(owner, id, background, signal, expires) {
    if (!owner || !id || !Number.isSafeInteger(expires) || signal.aborted || expires <= Date.now())
      throw refused(401, "model_queue_expired");
    if (requests.has(id)) throw refused(409, "model_request_already_queued");
    // Refuse a new request while the tier is unreadable. dispatch() rereads it.
    if (dynamic) slots = streamLimit();
    let state = owners.get(owner);
    if (!state && owners.size >= maxOwners) throw refused(429, "model_queue_full");
    if (!state) {
      state = { active: new Set(), waiting: [], nextOrder: 0 };
      owners.set(owner, state);
    }
    const count = state.active.size + state.waiting.length;
    // Separate admission from dispatch. The offline assistant can concurrently
    // enqueue a user prompt and three title/summary tasks, including active
    // work. Each owner still runs at most one model stream.
    const full = isolatedTg
      ? [...state.active, ...state.waiting].filter(job => job.background === background).length >= (background ? 3 : 1)
      : count >= 2 && (background || count > 2 || [...state.active].some(job => !job.background) ||
          state.waiting.some(job => !job.background));
    if (full)
      throw Object.assign(refused(429, "model_owner_queue_full"), {owner_jobs: count});
    requests.add(id);
    return wait(owner, state, { id, background, expires, signal, order: state.nextOrder++ },
      background ? backgroundDelayMs : 0);
  }
  acquire.streams = () => slots;
  // Read-only observation for the offline browser exercise. An active call
  // or a rejected arrival must never count as a queued cancellation.
  acquire.isWaiting = (owner, id) => owners.get(owner)?.waiting.some(job => job.id === id) === true;
  return acquire;
}
