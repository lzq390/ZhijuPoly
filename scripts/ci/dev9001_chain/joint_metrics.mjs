// P06 compares real browser clicks with portal HTTP and foreground M4 streams.
// All intervals are half-open. Only the private reconciliation uses request hashes.
import assert from 'node:assert/strict'
import {createHash} from 'node:crypto'

const users = 20
const digest = value => createHash('sha256').update(value).digest('hex').slice(0,16)
const member = index => Number.isInteger(index) && index >= 0 && index < users
const instant = ms => Number.isFinite(ms) && ms > 0
const covers = (interval,ms) => interval.start <= ms && ms < interval.end

function byMember(rows) {
  assert.ok(rows.length === users && rows.every(r => member(r.index)))
  const indexed = new Map(rows.map(row => [row.index,row]))
  assert.equal(indexed.size,users)
  return Array.from({length:users},(_,i) => indexed.get(i))
}

function peak(intervals,byOwner = false) {
  const events = intervals.flatMap(({start,end,index},i) => {
    const key = byOwner ? index : i
    return [[start,1,key],[end,-1,key]]
  })
  const active = new Map()
  let maximum = 0
  for (const [,delta,key] of events.sort((a,b) => a[0]-b[0] || a[1]-b[1])) {
    const count = (active.get(key) ?? 0)+delta
    assert.ok(count >= 0)
    if (count) active.set(key,count)
    else active.delete(key)
    maximum = Math.max(maximum,active.size)
  }
  assert.equal(active.size,0)
  return maximum
}

export function foregroundReady(row,observer) {
  return Boolean(row.turn) && observer.selected(row,'response').some(event =>
    event.background === false && event.status === 200 &&
    event.session === digest(row.session) && event.turn === digest(row.turn))
}

export function foregroundStreams(modelRows,observer) {
  const streams = [], seen = new Set(), sessions = new Map()
  for (const row of modelRows) {
    const {index,session,turn} = row
    assert.ok(member(index) && session && turn)
    if (sessions.has(session)) assert.ok(sessions.get(session) === index)
    sessions.set(session,index)
    // An observer may contain earlier turns in the same conversation.
    const selected = phase => observer.selected(row,phase).filter(event =>
      event.background === false && event.turn === digest(turn))
    const calls = selected('dispatch'), headers = selected('response'), releases = selected('leave')
    assert.equal(calls.length,row.kind === 'rf' ? 2 : 1)
    assert.equal(headers.length,calls.length)
    assert.equal(releases.length,calls.length)
    for (const call of calls) {
      const {request} = call
      assert.ok(/^[a-f0-9]{16}$/.test(request) && !seen.has(request))
      seen.add(request)
      const response = headers.find(e => e.request === request)
      const leave = releases.find(e => e.request === request)
      assert.ok(response?.status === 200 && leave && !leave.reason)
      assert.ok([call,response,leave].every(e => e.session === digest(session) &&
        Number.isFinite(e.time) && e.time >= 0))
      assert.ok(call.time <= response.time && response.time < leave.time)
      // The local provider admits a request before returning its headers.
      // Exclude the queue, grant and pre-header authorization. The relay's
      // tail includes settlement and delivery, so GPU timing is separate.
      streams.push({index,request,start:performance.timeOrigin+response.time,end:performance.timeOrigin+leave.time})
    }
  }
  return streams
}

// Project only verified, de-identified intervals. Keep sub-ms timestamps in
// the same coordinate system as the corresponding browser measurements.
export function streamTimeline(origin,entries,modelRows,verified) {
  assert.ok(instant(origin))
  const models = byMember(modelRows)
  const relative = t => t-origin
  const steps = Array(users).fill(0)
  const streams = [], gaps = []
  let last
  for (const {index,start,end} of verified.toSorted((a,b)=>a.start-b.start)) {
    assert.ok(member(index) && instant(start) && instant(end) && start < end && instant(models[index].clicked))
    // Overlapping or touching streams have no internal gap. A nested
    // stream's release must not truncate coverage from a longer stream.
    if (last !== undefined && start > last)
      gaps.push({start_ms:relative(last),end_ms:relative(start),gap_ms:start-last})
    last = Math.max(last ?? end,end)
    streams.push({index,step:++steps[index],model_click_ms:relative(models[index].clicked),
      headers_ms:relative(start),leave_ms:relative(end)})
  }
  assert.ok(steps.every((count,index) => count === (models[index].kind === 'rf' ? 2 : 1)))
  const first_header_ms = streams[0].headers_ms, last_leave_ms = relative(last)
  const samples = byMember(entries).map(({index,clicked}) => {
    assert.ok(instant(clicked))
    const active = verified.filter(s => covers(s,clicked))
    const click_ms = relative(clicked)
    const miss = active.length ? null : click_ms < first_header_ms ? 'before' :
      click_ms >= last_leave_ms ? 'after' : 'gap'
    return {index,click_ms,models:active.length,own_models:active.filter(s=>s.index === index).length,miss}
  })
  return {first_header_ms,last_leave_ms,streams,gaps,samples}
}

export function jointMetrics(entries,portalRows,modelRows,observer) {
  const clicks = byMember(entries), portals = byMember(portalRows).map(({result:r}) => {
    assert.ok(r.status === 200 && !r.error && r.active && r.state === 'succeeded' && r.replayed === false)
    assert.ok(instant(r.start) && instant(r.end) && r.start < r.end)
    return {start:r.start,end:r.end}
  })
  const streams = foregroundStreams(modelRows,observer)
  const samples = clicks.map(({index,clicked,ready}) => {
    assert.ok(instant(clicked) && instant(ready) && clicked < ready)
    const active = streams.filter(r => covers(r,clicked))
    const own_portal = covers(portals[index],clicked)
    const own_models = active.filter(r => r.index === index).length
    return {index,from_send_ms:Math.round(clicked-portals[index].start),
      until_end_ms:Math.round(portals[index].end-clicked),portals:portals.filter(r => covers(r,clicked)).length,own_portal,
      models:active.length,model_owners:new Set(active.map(r => r.index)).size,own_models,
      joint:own_portal && active.length > 0,own_joint:own_portal && own_models > 0}
  })
  const count = predicate => samples.filter(predicate).length
  const modelsAtClick = samples.map(r => r.models)
  const joint_hits = count(r => r.joint), portal_peak = peak(portals)
  const model_owners = new Set(streams.map(r => r.index)).size
  const summary = {clicks:clicks.length,portal_peak,model_requests:streams.length,model_owners,
    interaction_peak:peak(clicks.map(r => ({start:r.clicked,end:r.ready}))),model_peak:peak(streams),
    model_owner_peak:peak(streams,true),
    min_models_at_click:Math.min(...modelsAtClick),max_models_at_click:Math.max(...modelsAtClick),
    own_portal_hits:count(r => r.own_portal),model_hits:count(r => r.models > 0),
    own_model_hits:count(r => r.own_models > 0),joint_hits,own_joint_hits:count(r => r.own_joint),
    overlap_passed:portal_peak === users && model_owners === users && joint_hits >= 19,samples}
  return {summary,streams}
}


// A separate diagnostic. Reconcile each click against the union of this
// owner's four real network intervals, never the envelope from first to last.
// Relative times allow offline reconstruction without IDs or wall clocks.
export function continuousMetrics(entries,batches,modelRows,observer) {
  assert.equal(batches.length,4)
  const clicks = byMember(entries)
  const streams = foregroundStreams(modelRows,observer)
  assert.equal(streams.length,users)
  assert.equal(new Set(streams.map(s => s.index)).size,users)
  const groups = batches.map(byMember)
  assert.equal(new Set(groups.flat().map(r => r.key)).size,users*groups.length)
  const origin = Math.min(...clicks.map(r => r.login))
  assert.ok(instant(origin))
  const relative = t => t-origin
  const windows = clicks.map(({index}) => {
    let previous
    return groups.map(rows => {
      const {key,result:r} = rows[index]
      assert.ok(r.status === 200 && !r.error && r.active && r.state === 'succeeded' && r.replayed === false)
      assert.ok(key && r.previous === (previous?.key ?? null))
      const {start,end} = r.http
      assert.ok(instant(start) && instant(end) && start < end && instant(r.start) && instant(r.end) &&
        r.start < r.end && r.start <= start+1 && end <= r.end+1)
      assert.ok(!previous || (previous.end <= start && previous.parsed <= r.start))
      // Keep the original browser timestamps (including sub-ms clock
      // precision differences) so the components add up to the wire gap.
      const gap = {linked:Boolean(previous),gap_ms:previous ? start-previous.end : null,
        body_ms:previous ? previous.parsed-previous.end : null,
        handoff_ms:previous ? r.start-previous.parsed : null,
        send_ms:previous ? start-r.start : null}
      previous = {key,end,parsed:r.end}
      return {index,start,end,gap}
    })
  })
  const samples = clicks.map(({index,login,clicked,ready}) => {
    assert.ok(instant(login) && login < clicked && clicked < ready && instant(ready))
    const local = windows[index], step = local.findIndex(w => covers(w,clicked))
    const active = streams.filter(w => covers(w,clicked))
    const own = active.some(r => r.index === index)
    const miss = step !== -1 ? null : clicked < local[0].start ? 'before' :
      clicked >= local.at(-1).end ? 'after' : 'gap'
    return {index,login_ms:relative(login),click_ms:relative(clicked),ready_ms:relative(ready),
      step:step < 0 ? null : step+1,miss,models:active.length,own_model:own,
      joint:step >= 0 && active.length > 0,own_joint:step >= 0 && own,
      requests:local.map(({start,end,gap}) =>
        ({sent_ms:relative(start),received_ms:relative(end),...gap}))}
  })
  const count = key => samples.filter(s => s[key]).length
  const summary = {owners:users,requests:windows.flat().length,
    portal_peak:peak(windows.flat(),true),model_peak:peak(streams),
    portal_hits:samples.filter(s => s.step !== null).length,
    model_hits:count('models'),joint_hits:count('joint'),own_joint_hits:count('own_joint'),
    streams:streams.map(({index,start,end}) => ({index,start_ms:relative(start),end_ms:relative(end)})),samples}
  return {summary,streams}
}

// In the supplemental login only, the first session lists identify the
// owners furthest through preload. Break ties using actual exchange order.
// Never inspect a click or an RF result to decide who submits first.
export function supplementalGroup(sessions,exchanges) {
  const order = [...new Set([...sessions,...exchanges])]
  assert.ok(order.every(member))
  return new Set(order.slice(0,10))
}
