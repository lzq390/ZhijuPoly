// One in-memory queue belongs to one station router. No prompt or credential is stored here.
const refused = (status, message) => Object.assign(new Error(message), { status });

export function localModelQueue(maxOwners, slots = 1) {
  if (!Number.isInteger(maxOwners) || maxOwners < 1 || !Number.isInteger(slots) || slots < 1 || slots > maxOwners)
    throw Error("Invalid local model capacity");
  const owners = new Map(),
    requests = new Set();
  let active = 0,
    foregroundRun = 0;

  function available(background) {
    for (const [owner, state] of owners) {
      if (state.active) continue;
      const index = state.waiting.findIndex((job) => job.background === background);
      if (index !== -1) return [owner, state, index];
    }
  }

  function dispatch() {
    while (active < slots) {
      const selected = (foregroundRun >= maxOwners && available(true)) || available(false) || available(true);
      if (!selected) return;
      const [owner, state, index] = selected;
      const [job] = state.waiting.splice(index, 1);
      job.clear();
      if (job.signal.aborted || Date.now() >= job.expires) {
        requests.delete(job.id);
        if (!state.waiting.length) owners.delete(owner);
        job.reject(refused(401, "model_queue_expired"));
        continue;
      }
      owners.delete(owner);
      owners.set(owner, state);
      state.active = job;
      active++;
      foregroundRun = job.background ? 0 : Math.min(maxOwners, foregroundRun + 1);
      let finished = false;
      job.resolve(() => {
        if (finished) return;
        finished = true;
        active--;
        state.active = null;
        requests.delete(job.id);
        owners.delete(owner);
        if (state.waiting.length) owners.set(owner, state);
        dispatch();
      });
    }
  }

  return function acquire(owner, id, background, signal, expires) {
    if (!owner || !id || !Number.isSafeInteger(expires) || signal.aborted || expires <= Date.now())
      throw refused(401, "model_queue_expired");
    if (requests.has(id)) throw refused(409, "model_request_already_queued");
    let state = owners.get(owner);
    if (!state && owners.size >= maxOwners) throw refused(429, "model_queue_full");
    if (!state) {
      state = { active: null, waiting: [] };
      owners.set(owner, state);
    }
    const count = Number(Boolean(state.active)) + state.waiting.length;
    // A pending title can overlap a prior title or turn. Preserve one waiting
    // place for the user's first foreground request when both jobs are auxiliary.
    const titlesOnly = !state.active || state.active.background;
    if (count >= 2 && (background || count > 2 || !titlesOnly || state.waiting.some(job => !job.background)))
      throw Object.assign(refused(429, "model_owner_queue_full"), {owner_jobs: count});
    requests.add(id);
    return new Promise((resolve, reject) => {
      const job = { id, background, expires, signal, resolve, reject, clear };
      function clear() {
        clearTimeout(timer);
        signal.removeEventListener("abort", cancel);
      }
      function cancel() {
        const index = state.waiting.indexOf(job);
        if (index === -1) return;
        state.waiting.splice(index, 1);
        requests.delete(id);
        if (!state.active && !state.waiting.length) owners.delete(owner);
        clear();
        reject(refused(401, "model_queue_expired"));
      }
      const timer = setTimeout(cancel, expires - Date.now()).unref();
      signal.addEventListener("abort", cancel, { once: true });
      state.waiting.push(job);
      dispatch();
    });
  };
}
