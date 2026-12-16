// One in-memory queue belongs to one station router. No prompt or credential is stored here.
const refused = (status, message) => Object.assign(new Error(message), { status });

export function localModelQueue(maxOwners, capacity = 1, perOwner = 1,
                                { backgroundDelayMs = 0, capacityPollMs = 250 } = {}) {
  if (!Number.isInteger(maxOwners) || maxOwners < 1 || ![1, 2].includes(perOwner))
    throw Error("Invalid local model capacity");
  if (!Number.isSafeInteger(backgroundDelayMs) || backgroundDelayMs < 0 || backgroundDelayMs > 60000)
    throw Error("Invalid background delay");
  if (!Number.isSafeInteger(capacityPollMs) || capacityPollMs < 10 || capacityPollMs > 60000)
    throw Error("Invalid capacity poll interval");
  const dynamic = typeof capacity === "function";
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
      let finished = false;
      job.resolve(() => {
        if (finished) return;
        finished = true;
        active--;
        if (job.background) activeBackground--;
        state.active.delete(job);
        requests.delete(job.id);
        owners.delete(owner);
        if (state.active.size || state.waiting.length) owners.set(owner, state);
        dispatch();
      });
    }
    watch();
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
      state = { active: new Set(), waiting: [] };
      owners.set(owner, state);
    }
    const count = state.active.size + state.waiting.length;
    // A pending title can overlap a prior title or turn. Preserve one waiting
    // place for the user's first foreground request when both jobs are auxiliary.
    const titlesOnly = [...state.active].every(job => job.background);
    if (count >= 2 && (background || count > 2 || !titlesOnly || state.waiting.some(job => !job.background)))
      throw Object.assign(refused(429, "model_owner_queue_full"), {owner_jobs: count});
    requests.add(id);
    return new Promise((resolve, reject) => {
      const job = { id, background, expires, signal, resolve, reject, clear };
      let wake;
      if (background && backgroundDelayMs) {
        job.deferred = true;
        wake = setTimeout(() => {
          job.deferred = false;
          dispatch();
        }, backgroundDelayMs).unref();
      }
      function clear() {
        clearTimeout(wake);
        clearTimeout(timer);
        signal.removeEventListener("abort", cancel);
      }
      function cancel() {
        const index = state.waiting.indexOf(job);
        if (index === -1) return;
        state.waiting.splice(index, 1);
        requests.delete(id);
        if (!state.active.size && !state.waiting.length) owners.delete(owner);
        clear();
        reject(refused(401, "model_queue_expired"));
      }
      const timer = setTimeout(cancel, expires - Date.now()).unref();
      signal.addEventListener("abort", cancel, { once: true });
      state.waiting.push(job);
      dispatch();
    });
  }
  acquire.streams = () => slots;
  return acquire;
}
