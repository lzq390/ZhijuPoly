// Observe the first successful prewarm entry check in each new login.
// Predictions use separate, already authenticated portal sessions. Never
// wait for a click, an RF result or a model response to release traffic.
import assert from 'node:assert/strict'

const owners = 20
// Only coalesce the fallback timer. The marked history response is
// already near the end of the prewarm, so dispatch it immediately.
// Wait briefly for a second distinct owner, up to one history timeout
// when no other owner has even reached the entry check.
const historyWaitMs = 700
const joinMs = 100
const burstMs = 450
const crowdedBurstMs = 550
const initialWindowMs = 300
const crowdedOwners = 4
const firstWave = 8
const dispatchLeadMs = 80
const maxLeading = 10
const stamp = () => performance.timeOrigin + performance.now()

export function entrySchedule(supplement, now = stamp, schedule = setTimeout) {
  const slots = Array.from({length:owners}, () => ({gate:Promise.withResolvers()}))
  let timeout, burst, advance, first, deadline, leading = 0, cause
  let pending, joinTimer, authCount = 0, firstChecks, firstSignal, paired, overflow
  const release = (slot, group, source, at) => {
    if (slot.group) return
    clearTimeout(slot.fallback)
    Object.assign(slot,{group,source,release:at})
    slot.gate.resolve()
  }
  // A simultaneous index-order flush can give the slowest login the
  // shortest prediction. Prioritize those already through the entry check.
  const ordered = () => slots.filter(s=>!s.group).sort((a,b) =>
    (a.check?.seen ?? Infinity)-(b.check?.seen ?? Infinity))
  const flush = () => {
    clearTimeout(advance)
    clearTimeout(burst)
    const at = now()
    for (const slot of ordered()) release(slot,'deadline','deadline',at)
  }
  // When the first half of the eight RF slots already have requests
  // released in a short interval, allow later logins to catch up. A
  // solitary fast prediction still needs a compact launch window.
  // Count releases over 300 ms so a fourth signal delayed by a renderer
  // turn still counts. Bound the extension to 100 ms to leave time for
  // browser scheduling and network dispatch after the timer fires.
  const armDeadline = span => {
    clearTimeout(burst)
    clearTimeout(advance)
    deadline = first + span
    const target = deadline
    // Fill at most one RF wave with authorized owners, without waiting
    // for their UI, reading a result or observing pool occupancy. The
    // remaining predictions still have a single fixed launch deadline.
    advance = schedule(() => {
      if (target !== deadline) return
      const at = now()
      if (at >= target) return flush()
      for (const slot of ordered()) {
        if (leading >= firstWave || !slot.check) break
        slot.signal = at
        leading++
        release(slot,'entry','authorized',at)
      }
    },Math.max(0,target-dispatchLeadMs-now()))
    burst = schedule(() => {
      if (target === deadline) flush()
    },Math.max(0,target-now()))
  }
  const startBurst = second => {
    if (!pending) return
    clearTimeout(joinTimer)
    first = now()
    cause = pending.trigger
    paired = Boolean(second)
    armDeadline(burstMs)
    for (const slot of second ? [pending,second] : [pending]) {
      leading++
      release(slot,'entry',slot.trigger,first)
    }
    pending = undefined
  }
  const launch = (slot,source) => {
    if (slot.group) return
    if (slot.trigger) {
      if (slot === pending && source === 'history') startBurst()
      return
    }
    const at = now()
    if (deadline !== undefined && at >= deadline) return flush()
    // Reaching the early limit must not suppress the next owner's
    // eligibility. Keep the ten-owner cap and release the rest together.
    if (leading >= maxLeading) {
      overflow = {index:slots.indexOf(slot),source,at}
      return flush()
    }
    // A timeout and a history event for one owner can never form a pair.
    clearTimeout(slot.fallback)
    slot.trigger = source
    slot.signal = at
    if (first === undefined) {
      if (pending) return startBurst(slot)
      pending = slot
      firstChecks = authCount
      firstSignal = at
      if (source === 'history') return startBurst()
      joinTimer = schedule(() => startBurst(),firstChecks === 1 ? historyWaitMs : joinMs)
      return
    }
    leading++
    release(slot,'entry',source,at)
    if (leading === crowdedOwners && at-first <= initialWindowMs) armDeadline(crowdedBurstMs)
  }
  return {
    entryCheck:true,
    observe(index,{startTime,requestStart,responseStart}) {
      const slot = slots[index]
      if (slot.check) return // subsequent entry revalidation is not a launch signal
      const seen = now()
      slot.check = {startTime,requestStart,responseStart,seen}
      if (!supplement || slot.group) return
      authCount++
      clearTimeout(timeout)
      if (deadline !== undefined && seen >= deadline) flush()
      else if (deadline === undefined || seen+historyWaitMs < deadline)
        slot.fallback = schedule(()=>launch(slot,'timeout'),historyWaitMs)
    },
    // Ignore speculative requests that were already in flight at the
    // authorization boundary. Never read the history body or delay the UI.
    history(index,{startTime,requestStart,responseStart}) {
      const slot = slots[index], check = slot.check
      if (!check || slot.history || requestStart < 0 || responseStart < requestStart) return
      const sent = startTime + requestStart, headers = startTime + responseStart
      if (!(sent >= check.startTime + check.responseStart && Number.isFinite(headers))) return
      const seen = now()
      slot.history = {sent,headers,seen}
      if (supplement) launch(slot,'history')
    },
    prepared(index,at) {
      slots[index].prepared = at
    },
    start() {
      if (supplement) {
        timeout = schedule(() => {
          for (const {gate} of slots) gate.reject(Error('Missing prewarm check'))
        },30000)
      }
    },
    async dispatch(index) {
      const slot = slots[index]
      if (supplement) await slot.gate.promise
      else release(slot,'instant','instant',now())
      slot.dispatch = now()
    },
    close() {
      clearTimeout(timeout)
      clearTimeout(advance)
      for (const slot of slots) clearTimeout(slot.fallback)
      clearTimeout(joinTimer)
      clearTimeout(burst)
    },
    summary(epoch,entries,rows) {
      const relative = t => t - (performance.timeOrigin + epoch)
      assert.equal(entries.length,owners)
      assert.equal(rows.length,owners)
      const samples = slots.map(({check,release,dispatch,group,source,history,prepared,signal},index) => {
        const {login,clicked,button} = entries[index]
        const {start:fetch,http} = rows[index].result
        const {startTime,requestStart,responseStart,seen} = check
        assert.ok(entries[index].index === index && rows[index].index === index)
        assert.ok(startTime > 0 && requestStart >= 0 && responseStart >= requestStart)
        const auth = startTime + requestStart, headers = startTime + responseStart
        // Renderer, CDP and controller expose different clock precision.
        // Preserve signed differences. Do not clamp any in-flight interval.
        assert.ok([login,auth,headers,seen,release,dispatch,fetch,http.start,http.end,button,clicked]
          .every(Number.isFinite))
        assert.ok(login <= auth+1 && dispatch >= release && fetch+1 >= dispatch &&
          http.start+1 >= fetch && http.end > http.start && button <= clicked+1)
        assert.ok(group !== 'entry' || seen <= release)
        return {index,group,source,login_ms:relative(login),auth_start_ms:relative(auth),
          auth_headers_ms:relative(headers),observed_ms:relative(seen),
          signal_ms:signal === undefined ? null : relative(signal),
          history_start_ms:history ? relative(history.sent) : null,
          history_headers_ms:history ? relative(history.headers) : null,
          history_seen_ms:history ? relative(history.seen) : null,
          prepared_ms:Number.isFinite(prepared) ? relative(prepared) : null,
          release_ms:relative(release),
          dispatch_ms:relative(dispatch),fetch_ms:relative(fetch),sent_ms:relative(http.start),
          received_ms:relative(http.end),button_ms:relative(button),click_ms:relative(clicked)}
      })
      const common_ms = Math.min(...samples.map(r=>r.received_ms))-Math.max(...samples.map(r=>r.sent_ms))
      return {samples,common_ms,leading,cause:cause ?? 'instant',spread_ms:supplement ? deadline-first : 0,
        ...(supplement ? {firstChecks,paired,join_ms:first-firstSignal,
          overflow:overflow ? {index:overflow.index,source:overflow.source,signal_ms:relative(overflow.at)} : null} : {}),
        offset_ms:supplement ? Math.round(relative(first)) : 0}
    }
  }
}
