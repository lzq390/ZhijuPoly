// Disposable 9001 only. Keep all session keys, text and IDs out of exported timings.
import assert from 'node:assert/strict'
import {randomUUID} from 'node:crypto'

import {portal, agent, chatPath, prefix as assistantPrefix} from './origins.mjs'

const frameSelector = 'iframe[title="智聚万物智能体工作台"]'
const editorSelector = '[data-component="prompt-input"][role="textbox"][contenteditable="true"]'
const prefix = 'Joint history '
const pending = new WeakMap()
const timeout = 30000
const round = value => Math.round(value*100)/100
const plain = message => message.parts.filter(p => p.type === 'text' && !p.synthetic)
  .map(p => p.text).join('\n').trim()

export function oldAnswer(id,question,messages) {
  assert.ok(/^ses_[\w-]+$/.test(id) && typeof question === 'string' && question.trim())
  assert.ok(Array.isArray(messages) && messages.length === 2)
  const [ask,reply] = messages
  assert.ok(ask.info.sessionID === id && reply.info.sessionID === id)
  assert.ok(ask.info.role === 'user' && /^msg_[\w-]+$/.test(ask.info.id) && plain(ask) === question)
  assert.ok(reply.info.role === 'assistant' && reply.info.parentID === ask.info.id &&
    !reply.info.error && reply.info.finish === 'stop' && reply.info.time?.completed)
  assert.ok(plain(reply) && !reply.parts.some(p => p.type === 'tool'))
  return {turn:ask.info.id,answer:plain(reply)}
}

export async function markSession({frame,key,owner},id,question) {
  assert.ok(/^ses_[\w-]+$/.test(id))
  const title = prefix + randomUUID().slice(0,12)
  const messages = await frame.evaluate(async ({agent,key,id,title,assistantPrefix}) => {
    if (location.origin !== agent || history.state?.npPage !== key) throw Error('Unexpected workspace')
    const req = async (path, body) => {
      const r = await fetch(assistantPrefix + '/openscience-api/session/'+id+path+'?directory=%2Fopenscience%2Ffiles%2Fgeneral',{
        cache:'no-store', redirect:'error',signal:AbortSignal.timeout(15000),
        ...(body && {method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})})
      if (!r.ok) throw Error('Session marker failed')
      if (!body) return r.json()
    }
    await req('',{title})
    const row = await req('')
    if (row.id !== id || row.title !== title) throw Error('Incorrect saved session')
    return req('/message')
  },{agent,key,id,title,assistantPrefix})
  return {id,owner,title,...oldAnswer(id,question,messages)}
}

// Install the click listener in the portal document. For login-to-click,
// record exactly when the signed-in user's entry button becomes hit-testable.
// The login dialog can cover a mounted button throughout workspace preparation.
function armPortal({portal,agent,frameSelector,id,title,prefix,instant}) {
  if (self !== top || location.origin !== portal || location.pathname !== '/research-tools')
    throw Error('Unexpected portal')
  const button = '.np-sidebar-desktop button[data-module-id="home"]'
  const labels = '.np-sidebar-desktop .np-sidebar-session__main .np-sidebar-list-item__title'
  const now = () => performance.timeOrigin + performance.now()
  if (instant) performance.setResourceTimingBufferSize(2000)
  const state = window.__jointEntry = {}
  const events = new AbortController()
  const observer = new MutationObserver(sample)
  state.stop = () => {observer.disconnect(); events.abort()}
  function sample() {
    if (document.hidden) return
    if (!state.clicked) {
      if (state.point || !document.querySelector('.np-sidebar-desktop button[aria-label^="账号菜单："]')) return
      const b = document.querySelector(button)
      if (!b || b.disabled || b.closest('[inert]') || b.getAttribute('aria-current') === 'page') return
      const rect = b.getBoundingClientRect()
      const x = rect.left+rect.width/2, y = rect.top+rect.height/2
      if (!rect.width || !rect.height || !b.contains(document.elementFromPoint(x,y))) return
      state.button = now()
      state.point = {x,y}
      state.wake?.(state.point)
      return
    }
    const frame = document.querySelector(frameSelector)
    const home = document.querySelector('main[aria-busy="false"] [data-module-content="home"][data-module-phase="idle"]')
    if (location.pathname === '/' && home && !home.hasAttribute('inert') &&
        home.contains(frame) && frame?.getClientRects().length) state.shown ??= now()
    if (!state.snapshot || !state.authorized || state.source !== frame) return
    const visible = [...document.querySelectorAll(labels)].filter(el => el.getClientRects().length)
    if (visible.some(el => el.textContent.startsWith(prefix) && el.textContent !== title)) state.foreign = true
    if (visible.some(el => el.textContent === title)) state.list ??= now()
  }
  document.addEventListener('click',e => {
    if (e.isTrusted && e.target.closest(button)) state.clicked ??= performance.timeOrigin+e.timeStamp
  },{capture:true,signal:events.signal})
  document.addEventListener('nexpoly:workspace-entry-authorized',e => {
    if (state.clicked && e.target === document.querySelector(frameSelector)) {
      state.authorized ??= now()
      sample()
    }
  },{signal:events.signal})
  window.addEventListener('message',e => {
    const frame = document.querySelector(frameSelector), data = e.data
    if (e.origin !== agent || !frame || frame.contentWindow !== e.source || !state.clicked) return
    if (data?.namespace !== 'openscience.zhijupoly' || data.type !== 'general.sessions.snapshot' ||
        data.version !== 1 || !Array.isArray(data.sessions)) return
    const found = data.sessions.filter(row => row.title?.startsWith(prefix))
    if (found.some(row => row.id !== id || row.title !== title) || found.length > 1) state.foreign = true
    if (found.length === 1) {
      state.snapshot ??= now()
      state.source = frame
      sample()
    }
  },{signal:events.signal})
  observer.observe(document.body,{childList:true,attributes:true,subtree:true,characterData:true})
  // Recheck animated visibility even if a transition emits no further DOM mutation.
  state.sample = sample
  sample()
  if (instant && state.point) throw Error('Already logged in')
}

function armEditor({agent,editorSelector,probe}) {
  if (self === top || location.origin !== agent) return
  const state = window.__jointEditor = {}
  document.addEventListener('input',event => {
    if (event.isTrusted && event.target.matches(editorSelector) && event.target.innerText.trim() === probe)
      state.input = performance.timeOrigin + event.timeStamp
  },true)
}

export function summarizeEntry(phase,obs) {
  const {clicked,authorized,shown,input,list,snapshot,foreign,button,login,oldClick,oldBody} = obs
  assert.ok(['first','return','instant'].includes(phase) && !foreign)
  const ready = Math.max(input,list,shown,authorized)
  assert.ok([clicked,authorized,shown,input,list,snapshot,ready].every(Number.isFinite))
  assert.ok(clicked > 0 && Math.min(snapshot,authorized,shown) >= clicked-1)
  assert.ok(input+1 >= Math.max(shown,authorized) && list+1 >= Math.max(snapshot,authorized))
  const elapsed = at => round(Math.max(0,at-clicked))
  const out = {clicked,ready,authorized_ms:elapsed(authorized),shown_ms:elapsed(shown),
    input_ms:elapsed(input),snapshot_ms:elapsed(snapshot),list_ms:elapsed(list),ready_ms:elapsed(ready)}
  if (phase === 'instant') {
    assert.ok(Number.isFinite(login) && Number.isFinite(button) && button >= login && clicked+1 >= button)
    Object.assign(out,{login,button,login_to_button_ms:round(button-login),
      button_to_click_ms:round(Math.max(0,clicked-button)),login_to_ready_ms:round(ready-login)})
  }
  if (phase === 'return') {
    assert.ok(Number.isFinite(oldClick) && Number.isFinite(oldBody) && oldClick+1 >= ready && oldBody >= oldClick-1)
    Object.assign(out,{old_click:oldClick,old_body_ms:round(Math.max(0,oldBody-oldClick))})
  }
  return out
}

async function oldConversation(page,frame,{id,title,turn,answer}) {
  const path = chatPath(id)
  assert.ok(await frame.evaluate(path => location.pathname !== path,path))
  const button = page.locator('.np-sidebar-desktop').getByRole('button',{name:title,exact:true})
  await button.evaluate(el => el.addEventListener('click',e => {
    if (e.isTrusted) window.__jointEntry.oldClick = performance.timeOrigin+e.timeStamp
  },{once:true,capture:true}))
  await button.click({timeout})
  const handle = await frame.waitForFunction(({path,turn,answer}) => {
    if (location.pathname !== path || document.hidden) return
    const normalize = text => text.toLowerCase().match(/[a-z0-9]+/g)?.join(' ')
    const text = document.querySelectorAll('[data-message-id="'+turn+'"] [data-slot="session-turn-markdown"]')
    const node = [...text].at(-1)
    if (!node || !normalize(answer) || normalize(node.innerText) !== normalize(answer)) return
    const r = node.getBoundingClientRect(), x = (Math.max(r.left,0)+Math.min(innerWidth,r.right))/2
    const y = (Math.max(r.top,0)+Math.min(innerHeight,r.bottom))/2
    if (node.contains(document.elementFromPoint(x,y))) return {x,y}
  },{path,turn,answer},{timeout})
  const point = await handle.jsonValue()
  await handle.dispose()
  return page.evaluate(({x,y,frameSelector}) => {
    const frame = document.querySelector(frameSelector), b = frame.getBoundingClientRect()
    if (document.hidden || document.elementFromPoint(b.left+frame.clientLeft+x,b.top+frame.clientTop+y) !== frame)
      throw Error('History hidden')
    return {oldClick:window.__jointEntry.oldClick,oldBody:performance.timeOrigin+performance.now()}
  },{...point,frameSelector})
}

async function waitPoint(page) {
  // Resolve in the renderer as soon as the DOM observer sees the button.
  // No locator retry delay, handle cleanup or network probe precedes the click.
  return page.evaluate(() => new Promise((resolve,reject) => {
    const t = window.__jointEntry
    let frame
    const deadline = setTimeout(() => {
      cancelAnimationFrame(frame)
      reject(Error('Missing clickable assistant button'))
    },120000)
    t.wake = point => {
      clearTimeout(deadline)
      cancelAnimationFrame(frame)
      resolve(point)
    }
    const poll = () => {
      t.sample()
      if (t.point) t.wake(t.point)
      else frame = requestAnimationFrame(poll)
    }
    poll()
  }))
}

async function enter(page,state) {
  const {phase,marker,probe} = state
  const {x,y} = state.point ?? await waitPoint(page)
  await page.mouse.click(x,y)
  await page.waitForFunction(() => {
    const t = window.__jointEntry
    t.sample()
    return t.clicked && t.authorized && t.shown
  },null,{timeout})
  const frame = await (await page.locator(frameSelector).elementHandle()).contentFrame()
  const editor = frame.locator(editorSelector)
  await editor.click({timeout})
  await page.keyboard.insertText(probe)
  const input = await editor.evaluate((el,probe) => el.innerText.trim() === probe && window.__jointEditor.input,probe)
  assert.ok(Number.isFinite(input))
  await editor.fill('')
  await page.waitForFunction(() => {
    const t = window.__jointEntry
    t.sample()
    return t.foreign || t.list
  },null,{timeout})
  const summary = await page.evaluate(() => {
    const {stop,sample,source,point,wake,...row} = window.__jointEntry
    stop()
    const login = performance.getEntriesByName(location.origin+'/api/v1/auth/login').at(-1)
    return {...row,login:login && performance.timeOrigin+login.startTime}
  })
  assert.ok(!summary.foreign)
  const old = phase === 'return' ? await oldConversation(page,frame,marker) : {}
  return {frame,result:summarizeEntry(phase,{...summary,input,...old})}
}

async function arm(page,marker,phase,frame) {
  assert.ok(marker?.title.startsWith(prefix) && !pending.has(page))
  const instant = phase === 'instant', probe = 'check-'+randomUUID().slice(0,8)
  if (instant) await page.addInitScript(armEditor,{agent,editorSelector,probe})
  else await frame.evaluate(armEditor,{agent,editorSelector,probe})
  await page.evaluate(armPortal,{portal,agent,frameSelector,id:marker.id,title:marker.title,prefix,instant})
  const state = {marker,phase,probe}
  pending.set(page,state)
  if (instant) {
    // Do not wait for the host login helper's identity probes or the RF wave.
    state.inflight = enter(page,state).catch(error => ({error}))
  } else state.point = await waitPoint(page)
}

export async function installInstant(page,marker) {
  return arm(page,marker,'instant')
}

export async function prepareEntry(account,marker,phase) {
  assert.ok(['first','return'].includes(phase) && account.owner === marker.owner)
  const {page,frame} = account
  if (phase === 'return') await page.locator('.np-sidebar-desktop')
    .getByRole('button',{name:'实验工具',exact:true}).click()
  await page.waitForFunction(() => location.pathname === '/research-tools' &&
    !!document.querySelector('main[aria-busy="false"] [data-module-content="researchTools"][data-module-phase="idle"]')
      ?.getClientRects().length,null,{timeout})
  await arm(page,marker,phase,frame)
}

export async function measureEntry(account,phase) {
  const {page} = account, state = pending.get(page)
  assert.ok(state && state.phase === phase && account.owner === state.marker.owner)
  pending.delete(page)
  const {frame,result,error} = await (state.inflight ?? enter(page,state))
  if (error) throw error
  assert.ok(frame === account.frame)
  return result
}
