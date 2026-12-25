// Disposable browser bridge. The runner supplies private mounts and a loopback-only network namespace.
import assert from 'node:assert/strict'
import {execFileSync, spawn} from 'node:child_process'
import {createHash, randomUUID, X509Certificate} from 'node:crypto'
import {once} from 'node:events'
import fs from 'node:fs'
import {createRequire} from 'node:module'
import {setTimeout as delay} from 'node:timers/promises'
import {httpDev, portal as app, agent, prefix, assistantPath, pageCookie} from './origins.mjs'
import {launchClients} from './clients.mjs'
import {markedHistory} from './prewarm.mjs'
import {startRouter} from '../../../ops/openscience-per-user-dev/m2-router.mjs'

const root = '/run/dev9001', ui = '/run/ui', ops = 'ops/openscience-per-user-dev'
const ticketPath = '/api/v1/openscience/workspace-ticket', exchangePath = '/_nexpoly/auth/exchange'
const frameSelector = 'iframe[title="智聚万物智能体工作台"]'
const editorSelector = '[data-component="prompt-input"][role="textbox"][contenteditable="true"]'
const read = file => fs.readFileSync(file, 'utf8')
const digest = value => createHash('sha256').update(value).digest('hex')
const chromium = createRequire(process.cwd() + '/frontend/package.json')('playwright').chromium
const seen = new Set()
const requests = {logins:0, tickets:0, exchanges:0, shared:0}
const args = process.argv.slice(2)
const twenty = args.includes('--twenty')
const assistant = args.includes('--assistant')
const mixed = args.includes('--mixed')
const soak = args.includes('--soak')
const joint = Number(process.env.DEV9001_CHAIN_JOINT ?? 0)
const roles = twenty ? 'abcdefghijklmnopqrstu' : 'ab'
const label = twenty ? '20' : 'AB'
let step = 'preflight', browser, router, nginx, stopped, observer

function note(message) {
  step = message
  console.log(label, message)
}

async function signal(name, seconds = 30) {
  note('request ' + name)
  const path = root + '/' + name, until = performance.now() + seconds * 1000
  assert.ok(!fs.existsSync(path + '.ok'))
  fs.writeFileSync(path + '.request', '1', {flag:'wx', mode:0o600})
  while (!fs.existsSync(path + '.ok') || fs.statSync(path + '.ok').size === 0) {
    if (performance.now() >= until) throw Error('runner timeout')
    await delay(mixed || soak ? 10 : 100)
  }
  assert.equal(read(path + '.ok'), '1')
  note('completed ' + name)
}

async function start(users) {
  const registry = root + '/registry.json'
  const plan = JSON.parse(read(registry))
  assert.equal(plan.max_active, twenty ? 20 : 2)
  assert.ok(users.every(([id], i) => id === plan.owners[roles[i]].user_id))
  // Use the router's pinned UI, quota controls, session bootstrap and 30-second startup deadline.
  router = await startRouter({
    environment:'dev-9001', enabled:true, public_origin:agent, parent_origins:[app], quota_files:true,
    registry_json:registry, socket_dir:root, supervisor_socket:root + '/workspaces/supervisor.sock',
    service_token_file:root + '/key', ui_root:ui,
    ...(httpDev && {http_dev:true}),
    ...(assistant && {assistant:true}),
    ...((mixed || soak) && {mixed_gate:true}),
  }, undefined, observer?.observer)
}

async function stopRouter() {
  if (!router) return
  const closed = once(router, 'close')
  router.close()
  router.closeAllConnections()
  await closed
  router = null
}

function createCertificatePin() {
  fs.mkdirSync(root + '/tls', {recursive:true, mode:0o700})
  const cert = root + '/tls/fullchain.pem'
  execFileSync('openssl', ['req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=app.dev.test',
    '-addext','subjectAltName=DNS:app.dev.test,DNS:agent.dev.test','-keyout',root + '/tls/key.pem','-out',cert],
    {stdio:'pipe'})
  const spki = new X509Certificate(read(cert)).publicKey.export({type:'spki',format:'der'})
  return createHash('sha256').update(spki).digest('base64')
}

function startEdge() {
  const pin = httpDev ? null : createCertificatePin()
  const config = root + '/nginx.conf'
  fs.writeFileSync(config, execFileSync('python3', ['-B',ops + '/dev9001/edge.py','--parent',app,'--agent',agent,
    '--variant','isolated', ...(httpDev ? ['--http-dev'] : [])], {encoding:'utf8'}).replaceAll('/srv/dev9001/www','/tmp/bundles'))
  nginx = spawn('nginx', ['-e','stderr','-c',config,'-g','daemon off; master_process off;'], {stdio:'ignore'})
  stopped = once(nginx, 'exit')
  return pin
}

async function login([owner, user, password], ready, trace = {}, control = false, entry = null) {
  trace.phase = 'portal'
  const viewport = twenty ? {width:1280,height:800} : {width:1440,height:960}
  const ctx = await browser.newContext(owner,{viewport, reducedMotion:'reduce'})
  ctx.setDefaultTimeout(65000)
  let assistantRequested = false
  ctx.on('request', req => {
    const url = new URL(req.url())
    if (['9000','9011'].includes(url.port)) requests.shared++
    if (assistantPath(url) !== null || url.pathname === ticketPath) assistantRequested = true
  })
  // This script-free same-origin document keeps the original browser cookie jar
  // usable for negative checks after the real frame expires and unmounts.
  const probe = control ? null : await ctx.newPage()
  if (probe) assert.equal((await probe.goto(agent + prefix + '/_nexpoly/expired')).status(), 401)
  const page = await ctx.newPage()
  const observed = new Set()
  const warm = joint && !control ? (trace.warm = {}) : null
  page.on('response', res => {
    const url = new URL(res.url())
    const {origin} = url
    const pathname = assistantPath(url)
    const endpoint = origin === app && url.pathname === '/api/v1/auth/login' ? 'logins' :
      origin === app && url.pathname === ticketPath ? 'tickets' :
      pathname === exchangePath ? 'exchanges' : null
    if (endpoint) {
      const {startTime, responseStart} = res.request().timing()
      trace[endpoint] = Math.round(responseStart)
      if (endpoint === 'logins') trace.sent = startTime
      if (res.status() !== 200) trace.failure = endpoint + '-' + res.status()
    }
    if (res.status() !== 200) return
    if (endpoint) requests[endpoint]++
    if (endpoint === 'exchanges') {
      entry?.trigger?.exchanges?.add(entry.index)
      // Parse only after the wave. A malformed metric must not interrupt
      // the response callback, the entry click or station cleanup.
      if (warm) warm.exchangeTiming ??= res.headers()['server-timing']
    }
    if (warm && endpoint) warm[endpoint] ??= res.request().timing()
    if (warm && pathname === '/assets/index-production-52b20bca83f6.js')
      warm.gzip = res.headers()['content-encoding'] === 'gzip'
    if (warm && pathname !== null && res.request().method() === 'GET') {
      if (markedHistory({pathname,searchParams:url.searchParams},res.request().headers())) {
        warm.history ??= res.request().timing()
        entry?.trigger?.history?.(entry.index,res.request().timing())
      }
      if (pathname === '/_nexpoly/status' && res.request().headers()['x-nexpoly-entry-check'] === '1')
        warm.auth ??= res.request().timing()
    }
    if (pathname !== null && entry?.trigger && res.request().method() === 'GET') {
      const match = entry.trigger.entryCheck
        ? pathname === '/_nexpoly/status' && res.request().headers()['x-nexpoly-entry-check'] === '1'
        : pathname === '/openscience-api/session'
      if (match) {
        if (entry.trigger.entryCheck) entry.trigger.observe(entry.index,res.request().timing())
        else entry.trigger.session(entry.index)
      }
    }
    if (pathname !== null) observed.add(pathname)
  })
  await page.addInitScript(({app,agent,frameSelector}) => {
    if (location.origin !== app || self !== top) return
    const events = window.abEvents = {}
    addEventListener('message', event => {
      if (event.origin !== agent || event.source !== document.querySelector(frameSelector)?.contentWindow) return
      const data = event.data
      if (data?.type === 'nexpoly:openscience:ready') events.handoffId = data.handoff_id
      if (data?.type === 'nexpoly:openscience:login-prepared') {
        events.preparedAt ??= performance.timeOrigin + performance.now()
        events.prepared = true
      }
      if (data?.type === 'nexpoly:openscience:expired') events.expired = true
      if (['nexpoly:openscience:login-unavailable','nexpoly:openscience:error'].includes(data?.type))
        events.failed = data.reason || 'login-unavailable'
    })
    document.addEventListener('nexpoly:workspace-entry-authorized', () => { events.entered = true })
  }, {app,agent,frameSelector})
  await page.goto(app + '/research-tools', {waitUntil:'domcontentloaded'})
  if (httpDev) {
    assert.equal(page.url(), app + '/research-tools')
    assert.equal(await page.evaluate(() => window.isSecureContext), false)
  }
  const sidebar = page.locator('.np-sidebar-desktop')
  await sidebar.getByRole('button',{name:'游客账号菜单',exact:true}).click()
  await page.getByRole('menuitem',{name:'登录',exact:true}).click()
  const dialog = page.getByRole('dialog',{name:'登录工作空间'})
  await dialog.getByLabel('用户名',{exact:true}).fill(user)
  await dialog.getByLabel('密码',{exact:true}).fill(password)
  const submit = dialog.getByRole('button',{name:'登录',exact:true})
  trace.phase = 'login'
  // Keep every real UI and request intact. Hold only the imminent login POST
  // inside its own document, without passing its body through the controller.
  if (entry?.instant) await (await import('./joint_entry.mjs')).installInstant(page,entry.instant)
  let gate
  if (twenty && !control) {
    gate = await page.evaluateHandle(() => {
      const send = window.fetch
      const release = Promise.withResolvers()
      const state = {queued:false, open:release.resolve}
      window.fetch = async function(...args) {
        const [path, options] = args
        if (typeof path === 'string' && new URL(path,location.href).href === location.origin + '/api/v1/auth/login'
            && options?.method === 'POST') {
          window.fetch = send
          state.queued = true
          await release.promise
        }
        return Reflect.apply(send, this, args)
      }
      return state
    })
    await submit.click()
    await page.waitForFunction(state => state.queued, gate, {timeout:30000})
  }
  await ready()
  const began = performance.now()
  if (gate) {
    await gate.evaluate(state => state.open())
    await gate.dispose()
  } else await submit.click()
  const menu = sidebar.getByRole('button',{name:'账号菜单：' + user,exact:true})
  if (control) {
    await menu.waitFor()
    const verify = async () => {
      assert.ok(await page.evaluate(async id => {
        const state = await (await fetch('/api/v1/auth/session')).json()
        return state.authenticated && state.user.id === id && state.capabilities['openscience.private'] === false
      }, owner))
      assert.equal(await page.locator(frameSelector).count(), 0)
      assert.equal(assistantRequested, false)
    }
    await verify()
    return verify
  }
  trace.phase = 'prewarm'
  await page.waitForFunction(() => window.abEvents.prepared || window.abEvents.failed ||
    document.querySelector('[data-workspace-login-status]')?.textContent === '智能助手暂时未就绪')
  const {prepared,preparedAt,handoffId,failed} = await page.evaluate(() => window.abEvents)
  if (entry?.trigger?.entryCheck) entry.trigger.prepared(entry.index,preparedAt)
  if (['workspace_capacity','workspace_timeout','authority_unavailable','workspace_unavailable',
    'session_expired','stale_handoff','login-unavailable'].includes(failed)) trace.failure = failed
  assert.ok(prepared && handoffId)
  await menu.waitFor()
  const preparedMs = Math.round(performance.now() - began)
  trace.prepared = preparedMs
  trace.phase = 'entry'
  let frame
  if (entry) {
    // Entry has its own click barrier. The instant probe is already armed.
    frame = await (await page.locator(frameSelector).elementHandle()).contentFrame()
  } else {
    const clicked = performance.now()
    await sidebar.getByRole('button',{name:'智能助手',exact:true}).click()
    await page.waitForFunction(() => window.abEvents.entered)
    trace.entry = Math.round(performance.now() - clicked)
    trace.phase = 'editor'
    frame = await (await page.locator(frameSelector).elementHandle()).contentFrame()
    const editor = frame.locator(editorSelector)
    await editor.click()
    await page.keyboard.insertText('offline-probe')
    assert.equal(await editor.innerText(), 'offline-probe')
    await editor.fill('') // No submission or model inference.
    trace.editor = Math.round(performance.now() - clicked)
  }
  trace.phase = 'identity'
  for (const path of [exchangePath, '/assets/index-production-52b20bca83f6.js', '/openscience-api/session'])
    assert.ok(observed.has(path))
  const {key,timing} = await frame.evaluate(() => ({key:history.state.npPage,timing:window.__npLoginTiming}))
  if (warm) Object.assign(warm,{frame:timing,prepared:preparedAt})
  const loginId = await page.evaluate(async id => {
    const state = await (await fetch('/api/v1/auth/session')).json()
    return state.authenticated && state.user.id === id && state.session_id
  }, owner)
  for (const id of [key,loginId,handoffId]) {
    assert.ok(id && !seen.has(id))
    seen.add(id)
  }
  const cookies = await ctx.cookies()
  assert.ok(assistantPath(new URL(frame.url())) !== null)
  const loginCookie = httpDev ? 'nexpoly_dev_9001_http' : 'nexpoly_dev_9001'
  assert.ok(cookies.some(c => c.name === loginCookie && c.domain === new URL(app).hostname &&
    c.secure === !httpDev && c.httpOnly))
  assert.ok(cookies.some(c => c.name === pageCookie(key) && c.domain === new URL(agent).hostname &&
    c.secure === !httpDev && c.httpOnly && c.path === prefix + '/'))
  if (httpDev) {
    const portalCookies = await ctx.cookies(app + '/api/v1/auth/session')
    assert.ok(portalCookies.some(c => c.name === loginCookie))
    assert.ok(!portalCookies.some(c => c.name === pageCookie(key)))
  }
  const account = {owner,page,frame,probe,key,loginId,handoffId,preparedMs,trace}
  assert.equal(await status(account), 200)
  return account
}

async function enter(users,options = null) {
  const release = Promise.withResolvers()
  let count = 0
  const enterOne = async (user, trace, index) => {
    try {
      return await login(user, async () => {
        if (++count === users.length) {
          options?.prepared?.resolve()
          release.resolve(true)
        }
        assert.ok(await release.promise)
        if (options?.start) await options.start
      }, trace, false, options && {index,instant:options.markers?.[index],trigger:options.trigger})
    } catch (error) {
      // No partial login wave if a portal failed before the submit barrier.
      options?.prepared?.reject(error)
      release.resolve(false)
      throw error
    }
  }
  if (twenty) return parallel('login', users, enterOne)
  const group = await Promise.all(users.map(user => enterOne(user)))
  console.log('AB portal + assistant UI ready ms', JSON.stringify(group.map(a => a.preparedMs)))
  if (httpDev && assistant) console.log('AB assistant entry ms', JSON.stringify({
    entry:group.map(a => a.trace.entry), editor:group.map(a => a.trace.editor),
  }))
  return group
}

function status({probe,key}, pageKey = key) {
  return probe.evaluate(async ({id,prefix}) => (await fetch(prefix + '/_nexpoly/status',{
    cache:'no-store', headers:{'X-Nexpoly-Page':id,'X-Nexpoly-Entry-Check':'1'},
  })).status, {id:pageKey,prefix})
}

async function file(account, method, path, value, denied = false) {
  // Live operations use the real child bootstrap's window.fetch. It adds the
  // page header itself. Only retired pages use an explicit original page key.
  const target = denied ? account.probe : account.frame
  return target.evaluate(async ({method,path,value,key,prefix}) => {
    const query = new URLSearchParams({directory:'/openscience/files/general'})
    const headers = key ? {'X-Nexpoly-Page':key} : {}
    let body
    if (method === 'GET') query.set('path',path)
    else {
      headers['Content-Type'] = 'application/json'
      body = JSON.stringify({path,content:value})
    }
    const r = await fetch(prefix + '/openscience-api/file/content?' + query, {method,headers,body})
    if (prefix && r.ok && method === 'GET' &&
        (r.headers.get('content-disposition') !== 'attachment' ||
         !r.headers.get('content-security-policy')?.includes("sandbox; default-src 'none'") ||
         r.headers.get('x-content-type-options') !== 'nosniff')) throw Error('Unsafe workspace document')
    return {status:r.status, content:method === 'GET' && r.ok ? (await r.json()).content : null}
  }, {method,path,value,prefix,key:denied ? account.key : null})
}

async function readBack(account, path, value) {
  const result = await file(account,'GET',path)
  assert.equal(result.status,200)
  assert.ok(result.content === value)
}

async function write(account, path, value) {
  const result = await file(account,'PUT',path,value)
  if (result.status !== 204) assert.equal(result.status,200)
}

async function round(pair, path, values) {
  await Promise.all(pair.map((account,i) => write(account,path,values[i])))
  await Promise.all(pair.map((account,i) => readBack(account,path,values[i])))
}

async function stale(account, expectExpiry = false) {
  // A missing cookie would also yield 401, without exercising the old grant.
  const cookies = await account.probe.context().cookies(agent + prefix + '/_nexpoly/status')
  assert.ok(cookies.some(c => c.name === pageCookie(account.key)))
  assert.equal(await status(account),401)
  for (const method of ['GET','PUT','DELETE']) {
    const result = await file(account,method,'same.txt',method === 'PUT' ? 'blocked' : undefined,true)
    assert.equal(result.status,401)
  }
  if (expectExpiry) await account.page.waitForFunction(() => window.abEvents.expired, null, {timeout:15000})
  // A disabled assistant binding must not revoke the portal login.
  assert.ok(await account.page.evaluate(async id => {
    const state = await (await fetch('/api/v1/auth/session')).json()
    return state.authenticated && state.session_id === id
  }, account.loginId))
}

// Keep the unredeemed ticket in the active portal document, outside test output.
async function issue(page, expected) {
  const response = await page.evaluateHandle(async path => {
    const state = await (await fetch('/api/v1/auth/session')).json()
    const r = await fetch(path, {method:'POST', body:'{}', headers:{
      'X-CSRF-Token':state.csrf_token, 'X-Session-Context':state.session_id, 'Content-Type':'application/json',
    }})
    return {status:r.status, data:r.ok ? await r.json() : null, at:performance.now()}
  }, ticketPath)
  assert.equal(await response.evaluate(value => value.status),expected)
  return response
}

async function deniedExchange(ticket) {
  const denied = await ticket.evaluate(async ({data,at}, {agent,prefix,frameName,browserId}) => {
    if (data.exchange_url !== agent + prefix + '/_nexpoly/auth/exchange') return false
    const frame = document.createElement('iframe')
    frame.name = frameName
    frame.hidden = true
    const form = document.createElement('form')
    form.method = 'POST'
    form.action = data.exchange_url
    form.target = frame.name
    for (const [name,value] of Object.entries({ticket:data.ticket,handoff_id:data.handoff_id,browser_id:browserId})) {
      const input = document.createElement('input')
      Object.assign(input,{type:'hidden',name,value})
      form.append(input)
    }
    document.body.append(frame,form)
    return new Promise(resolve => {
      const finish = ok => {
        clearTimeout(timer)
        removeEventListener('message', receive)
        frame.remove()
        form.remove()
        resolve(ok)
      }
      const receive = event => {
        if (event.source !== frame.contentWindow || event.origin !== agent || event.data?.handoff_id !== data.handoff_id) return
        finish(event.data.type === 'nexpoly:openscience:error' && event.data.reason === 'session_expired' &&
          performance.now() - at < data.expires_in * 1000 - 1000)
      }
      const timer = setTimeout(() => finish(false), 8000)
      addEventListener('message', receive)
      form.submit()
    })
  }, {agent,prefix,frameName:randomUUID(),browserId:randomUUID()})
  assert.ok(denied)
  await ticket.dispose()
}

// Keep only durations, HTTP statuses, fixture slots and enumerated failure reasons in evidence.
const elapsed = start => Math.round(performance.now() - start)

function distribution(values) {
  const sorted = values.toSorted((a,b) => a-b)
  const quantile = q => sorted[Math.ceil(q * sorted.length) - 1]
  return {n:values.length,p50:quantile(.5),p95:quantile(.95),max:sorted.at(-1)}
}

async function parallel(name, rows, operation, offset = 0) {
  note(name)
  const traces = rows.map((_,i) => ({slot:roles[offset+i], phase:name}))
  const start = performance.now()
  const results = await Promise.allSettled(rows.map(async (row,i) => {
    const trace = traces[i]
    const began = performance.now()
    try {
      return await operation(row,trace,i)
    } finally {
      trace.duration = elapsed(began)
    }
  }))
  const failures = []
  results.forEach((result,i) => {
    if (result.status === 'fulfilled') return
    const {slot, phase, failure} = traces[i]
    const {name,actual} = result.reason ?? {}
    const code = Number.isInteger(actual) && actual >= 100 && actual < 600 ? 'HTTP-' + actual :
      name === 'TimeoutError' ? 'timeout' : name === 'AssertionError' ? 'assertion' : 'browser'
    failures.push({slot,phase,reason:failure ?? code})
  })
  const stats = {wall:elapsed(start)}
  for (const key of ['logins','tickets','exchanges','prepared','entry','editor','duration']) {
    const samples = traces.map(t => t[key]).filter(t => Number.isFinite(t) && t >= 0)
    if (samples.length) stats[key] = distribution(samples)
  }
  const sends = traces.map(t => t.sent).filter(Number.isFinite)
  if (sends.length) stats.loginDispatchSpan = Math.round(Math.max(...sends) - Math.min(...sends))
  if (sends.length === 20 && stats.logins?.n === 20)
    stats.loginCommonOverlap = Math.max(0,Math.round(Math.min(...traces.map(t => t.sent + t.logins)) - Math.max(...sends)))
  console.log('20',name,'ms', JSON.stringify(stats), 'failures', JSON.stringify(failures))
  assert.equal(failures.length,0)
  if (name === 'login') assert.ok(stats.loginCommonOverlap > 0, 'Expected overlapping login requests')
  return results.map(r => r.value)
}

async function cohort(users, tg) {
  const [control] = await parallel('disabled-control',users.slice(20),(user,t) => login(user,async () => {},t,true),20)
  const accounts = await enter(users.slice(0,20))
  assert.equal(new Set(accounts.map(a => a.page.context())).size,20)
  assert.deepEqual(requests,{logins:21,tickets:20,exchanges:20,shared:0})
  await signal('cohort-ready',90)
  await parallel('crossed-page-380',accounts,async (a,_,i) => {
    for (let j=1; j<accounts.length; j++)
      assert.equal(await status(a,accounts[(i+j)%accounts.length].key),401)
  })
  if (httpDev) {
    // Keep each account's own login and add a neighbour's *valid* page
    // cookie. The copied page key and cookie together must still fail.
    const pages = await Promise.all(accounts.map(async a => {
      const all = await a.page.context().cookies(agent + prefix + '/_nexpoly/status')
      const cookie = all.find(c => c.name === pageCookie(a.key))
      assert.ok(cookie)
      return cookie
    }))
    await parallel('crossed-cookie-20',accounts,async (a,_,i) => {
      const j = (i+1)%accounts.length
      const ctx = a.page.context()
      await ctx.addCookies([pages[j]])
      try {
        assert.equal(await status(a,accounts[j].key),401)
        assert.equal(await status(a),200)
      } finally {
        await ctx.clearCookies({name:pages[j].name})
      }
    })
  }
  // All writes complete before any read. A shared path would fail this round.
  const same = 'same.txt'
  const content = (t,version) => t.slot.toUpperCase() + '-' + version
  await parallel('write',accounts,(a,t) => write(a,same,content(t,'v1')))
  await parallel('read',accounts,(a,t) => readBack(a,same,content(t,'v1')))
  note('Tg active')
  await tg('active',accounts)
  await signal('revoke-a')
  await parallel('revoked-denial',accounts.slice(0,1),a => stale(a,true))
  const retained = accounts.slice(1)
  await parallel('still-active',retained,async (a,t) => {
    assert.equal(await status(a),200)
    await readBack(a,same,content(t,'v1'))
  },1)
  await parallel('write-after-revoke',retained,(a,t) => write(a,same,content(t,'live')),1)
  await parallel('read-after-revoke',retained,(a,t) => readBack(a,same,content(t,'live')),1)
  note('Tg revoked')
  await tg('revoked',accounts)
  await control()
  assert.deepEqual(requests,{logins:21,tickets:20,exchanges:20,shared:0})
  console.log('20 PASS disabled control, same-path isolation, revoked A, 19 retained', JSON.stringify(requests))
}

async function run() {
  assert.deepEqual(fs.readFileSync('/proc/net/dev','utf8').trim().split('\n').slice(2).map(line => line.split(':')[0].trim()), ['lo'])
  for (const key of Object.keys(process.env)) if (/proxy/i.test(key)) delete process.env[key]
  if (assistant) {
    assert.deepEqual(args.toSorted(), mixed || soak ? ['--assistant',mixed ? '--mixed' : '--soak','--tg','--twenty'] :
      twenty ? ['--assistant','--tg','--twenty'] : ['--assistant','--tg'])
    observer = (await import('./assistant.mjs')).observeAssistant()
  } else if (twenty) assert.deepEqual(args.toSorted(),['--tg','--twenty'])
  else assert.ok(args.length === 0 || (args.length === 1 && args[0] === '--tg'))
  const tg = args.length && !assistant ? (await import('./tg.mjs'))[twenty ? 'checkTwenty' : 'checkTg'] : async () => {}
  assert.equal(typeof tg,'function')
  const users = JSON.parse(read(root + '/fixture'))
  assert.equal(users.length, roles.length)
  assert.equal(digest(read(ui + '/index.html')), '98d73cc0ab6b6504ec0ee2f9bba49f5a98f78486f2ca16fa37aa97ce6eb5fe71')
  const [theme, preparation] = read(ui + '/openscience-theme-preload.js').split('\n// NexPoly isolated login preparation\n')
  assert.equal(digest(theme), '72fdb9ad513c9411991c08261cb2b461d8b76f045946f83f335ab7610194582c')
  assert.ok(preparation === read(ops + '/login-ready.js'))
  await start(users)
  const pin = startEdge()
  // Eighty member contexts and one control can otherwise serialize
  // network dispatch through a single browser process. Share the same
  // taskset, loopback, router, certificate pin and 20-user barriers.
  const clientCount = joint > 1 || (httpDev && twenty && !assistant) ? 4 : 1
  browser = await launchClients(users.map(([id]) => id),clientCount,() => chromium.launch({args:[
    '--disable-background-networking','--no-proxy-server',
    ...(httpDev ? [] : [
      '--ignore-certificate-errors-spki-list=' + pin,
      '--host-resolver-rules=MAP app.dev.test 127.0.0.1,MAP agent.dev.test 127.0.0.1,MAP * ~NOTFOUND',
    ]),
  ]}))
  if (assistant) {
    const control = twenty ? await login(users.at(-1), async () => {}, {}, true) : null
    const count = twenty ? 20 : 2
    const accounts = await enter(users.slice(0, count))
    assert.equal(new Set(accounts.map(a => a.page.context())).size,count)
    assert.deepEqual(requests,{logins:users.length,tickets:count,exchanges:count,shared:0})
    await signal('cohort-ready',90)
    note(soak ? 'assistant multi-turn and '+(process.env.DEV9001_CHAIN_PROFILE ?? 'sustained reads') :
      mixed ? 'mixed assistant and portal Tg' : 'assistant real model and delegated Tg')
    const revoke = async () => {
      await signal('revoke-a')
      await stale(accounts[0], true)
      await Promise.all(accounts.slice(1).map(async a => assert.equal(await status(a),200)))
    }
    if (joint) {
      assert.ok(soak && process.env.DEV9001_CHAIN_PROFILE === 'nine')
      const extra = process.env.DEV9001_CHAIN_EXTRA === '1'
      await (await import('./joint.mjs')).verifyJoint(accounts,observer,revoke,signal,
        options => enter(users.slice(0,20),options),status,joint,extra)
      const total = 20*(3+Number(extra))
      await control()
      assert.deepEqual(requests,{logins:total+1,tickets:total,exchanges:total,shared:0})
      const contexts = browser.counts()
      assert.deepEqual(contexts,Array.from({length:clientCount},(_,i) => total/clientCount + Number(i === 0)))
      console.log(label,'Chromium contexts',JSON.stringify({contexts}))
      console.log(label,'PASS joint logins and independent handoffs',JSON.stringify(requests))
      return
    }
    if (soak) await (await import('./soak.mjs')).verifySoak(accounts, observer, revoke, signal)
    else if (mixed) await (await import('./mixed.mjs')).verifyMixed(accounts, observer, revoke, signal)
    else await (await import('./assistant.mjs')).verifyAssistant(accounts, observer, revoke)
    await control?.()
    assert.deepEqual(requests,{logins:users.length,tickets:count,exchanges:count,shared:0})
    console.log(label, 'PASS assistant signed in and isolated', JSON.stringify(requests))
    return
  }
  if (twenty) return cohort(users,tg)

  note('two fresh logins')
  const [a,b] = await enter(users)
  const pair = [a,b]
  assert.deepEqual(await Promise.all([status(a,b.key),status(b,a.key)]), [401,401])
  const version = n => ['A-v' + n,'B-v' + n]
  const same = 'same.txt', extra = 'extra.txt', extras = ['A-extra','B-extra']
  await round(pair,same,version(1))
  note('baseline readback and crossed page denial passed')
  await tg('active',pair)
  await signal('checkpoint',180)
  await Promise.all(pair.map((account,i) => readBack(account,same,version(1)[i])))
  for (let n = 2; n <= 5; n++) await round(pair,same,version(n))
  await round(pair,extra,extras)
  note('five parallel same-path rounds and two new files verified')

  const ticket = await issue(a.page,200)
  await signal('revoke-a')
  await deniedExchange(ticket)
  await (await issue(a.page,403)).dispose()
  await stale(a,true)
  assert.equal(await status(b),200)
  await write(b,same,'B-live')
  await readBack(b,same,'B-live')
  note('binding revoked, unexpired ticket rejected, new issuance denied, A page expired and B writable')
  await tg('revoked',pair)
  await signal('enable-a')
  await stale(a)
  const [renewed] = await enter([users[0]])
  await readBack(renewed,same,'A-v5')
  await write(renewed,same,'A-enabled')
  const latest = ['A-enabled','B-live']
  const verify = async (account,i) => {
    await readBack(account,same,latest[i])
    await readBack(account,extra,extras[i])
  }
  await Promise.all([renewed,b].map(verify))
  note('A re-enabled, fresh authorization and both final pre-restore states verified')
  await signal('close-all')
  await Promise.all([stale(renewed,true),stale(b,true)])
  await stopRouter()
  await signal('restore',240)
  await start(users)
  await signal('open-all')
  await Promise.all([a,renewed,b].map(account => stale(account)))
  note('all previous assistant sessions denied after reopening, platform logins retained')
  const fresh = await enter(users)
  await Promise.all(fresh.map(verify))
  note('fresh logins read both restored files per owner')
  await tg('restored',fresh)
  await write(fresh[0],same,'A-recovered')
  await readBack(fresh[0],same,'A-recovered')
  await verify(fresh[1],1)
  assert.deepEqual(requests,{logins:5,tickets:6,exchanges:6,shared:0})
  console.log('AB PASS restored A writes, B unchanged', JSON.stringify(requests))
}

try {
  await run()
} catch (error) {
  // Failure messages emitted by browser automation can contain form data or private URLs.
  const location = String(error?.stack).match(/(?:browser|tg|assistant|mixed|soak|business|nine|joint|joint_entry|joint_metrics|prewarm|supplement|overload)\.mjs:\d+:\d+/)?.[0]
  console.error(label,'failed at', step, error?.name, location ?? '', JSON.stringify(requests))
  process.exitCode = 1
  // An unsuccessful concurrent wave can still have pending client reads.
  // Keep the parent's private database and disk cleanup reachable even if
  // browser or socket shutdown never resolves. A timeout is always a failure.
  setTimeout(() => process.exit(1), 30000).unref()
} finally {
  try {
    await browser?.close()
  } finally {
    try { await stopRouter() }
    finally { if (nginx) { nginx.kill('SIGTERM'); await stopped } }
  }
}
