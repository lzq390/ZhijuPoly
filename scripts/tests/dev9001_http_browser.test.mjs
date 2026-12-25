// Synthetic browser fixture. Intercept every request, including those for
// the literal development IP. Never contact a station or load a real session.
import assert from 'node:assert/strict'
import {createRequire} from 'node:module'
import {test} from 'node:test'
import {newChatComposer} from '../ci/openscience_chat_diagnostics.mjs'
import {observeModelAnswer} from '../ci/openscience_model_queue_status.mjs'

const {chromium} = createRequire(new URL('../../frontend/package.json',import.meta.url))('playwright')

async function endpoints(mode) {
  const saved = process.env.DEV9001_CHAIN_HTTP
  try {
    process.env.DEV9001_CHAIN_HTTP = mode
    return await import('../ci/dev9001_chain/origins.mjs?mode=' + mode)
  } finally {
    if (saved === undefined) delete process.env.DEV9001_CHAIN_HTTP
    else process.env.DEV9001_CHAIN_HTTP = saved
  }
}

for (const mode of ['1','0']) {
  const http = mode === '1'
  test((http ? 'HTTP path' : 'HTTPS origin') + ' selects the assistant frame and its visible conversation',async () => {
    const {portal, agent, prefix, assistantPath, chatPath, pageCookie} = await endpoints(mode)
    assert.equal(portal,http ? 'http://114.214.255.154:9001' : 'https://app.dev.test:9001')
    assert.equal(agent,http ? portal : 'https://agent.dev.test:9001')
    assert.equal(prefix,http ? '/assistant' : '')
    assert.equal(pageCookie('abc'),http ? 'np_os_dev9001_http_abc' : '__Host-np_os_dev9001_abc')
    assert.equal(assistantPath(new URL(portal + '/api/v1/auth/login')),null)
    assert.equal(assistantPath(new URL(portal + '/assistant-extra/openscience-api/session')),null)
    assert.equal(assistantPath(new URL(agent + prefix + '/_nexpoly/status')),'/_nexpoly/status')
    const session = 'ses_test'
    const browser = await chromium.launch({args:['--disable-background-networking','--no-proxy-server']})
    try {
      const page = await browser.newPage({offline:true,serviceWorkers:'block'})
      page.setDefaultTimeout(5000)
      await page.route('**/*',route => {
        const url = new URL(route.request().url())
        const html = body => route.fulfill({contentType:'text/html; charset=utf-8',body})
        // Deliberately place another same-origin iframe before the workspace.
        if (url.href === portal + '/research-tools') return html(`
          <div class="np-sidebar-desktop">
            <button onclick="startChat()">新建对话</button>
            <script>
              async function startChat() {
                // An unrelated same-origin page can issue the same POST first.
                if (${http}) await fetch('${prefix}/openscience-api/session',{method:'POST'})
                document.getElementById('agent').contentWindow.postMessage('new','${agent}')
              }
            </script>
          </div>
          <iframe src="/portal-frame"></iframe>
          <iframe id="agent" src="${agent+prefix}/workspace"></iframe>`)
        if (url.href === portal + '/portal-frame') return html('<div>portal</div>')
        if (assistantPath(url) === '/workspace') return html(`
          <div data-component="prompt-input" role="textbox" contenteditable="true">Prompt</div>
          <main data-message-id="turn"><div data-slot="session-turn-markdown">White</div></main>
          <script>addEventListener('message', async event => {
            if (event.source !== parent || event.origin !== '${portal}') return
            if (event.data === 'new') {
              const response = await fetch('${prefix}/openscience-api/session',{method:'POST'})
              const session = await response.json()
              history.replaceState({},'', '${prefix}/chat/' + session.id)
            } else {
              parent.postMessage({namespace:'openscience.zhijupoly',version:1,type:'general.sessions.snapshot'},'${portal}')
            }
          })</script>`)
        if (assistantPath(url) === '/openscience-api/session' && route.request().method() === 'POST')
          return route.request().frame() === page.mainFrame()
            ? route.fulfill({status:409})
            : route.fulfill({json:{id:session}})
        return route.abort()
      })
      await page.goto(portal + '/research-tools')
      assert.equal(await page.evaluate(() => isSecureContext),!http)
      const frame = await (await page.locator('#agent').elementHandle()).contentFrame()
      const {id} = await newChatComposer(page,frame,agent,prefix)
      assert.equal(id,session)
      assert.equal(frame.url(),agent + chatPath(session))
      await frame.evaluate(observeModelAnswer,{session,prefix})
      await frame.evaluate(() => {
        window.__npLocalModelObservation.armed = true
        document.body.classList.add('sample')
      })
      assert.ok(await frame.evaluate(() => window.__npLocalModelObservation.first > 0))
    } finally {
      await browser.close()
    }
  })
}

test('HTTP stops the selected active composer once, without a direct abort fallback', async t => {
  t.mock.property(process, 'env', {...process.env, DEV9001_CHAIN_HTTP:'1'})
  const {stopFromComposer} = await import('../ci/dev9001_chain/stop.mjs')
  const {portal, prefix, chatPath} = await endpoints('1')
  const browser = await chromium.launch({args:['--disable-background-networking','--no-proxy-server']})
  t.after(() => browser.close())
  const page = await browser.newPage({offline:true,serviceWorkers:'block'})
  const session = 'ses_running', key = 'test-page'
  const abort = prefix + '/openscience-api/session/' + session + '/abort'
  let status = 200
  const posts = []
  await page.route('**/*', async route => {
    const req = route.request()
    const html = body => route.fulfill({contentType:'text/html; charset=utf-8',body})
    if (req.url() === portal + '/') return html(`
      <iframe id="other" src="${chatPath('ses_other')}"></iframe>
      <iframe id="active" src="${chatPath(session)}"></iframe>`)
    if (req.url() === portal + abort && req.method() === 'POST') {
      posts.push([req.frame().url(),req.headers()['x-nexpoly-page']])
      return route.fulfill({status,json:status === 200})
    }
    if (req.url().startsWith(portal + prefix + '/chat/')) return html(`
      <form>
        <div data-component="prompt-input" role="textbox" contenteditable="true"></div>
        <button type="submit" icon="stop" aria-label="Interrompre">■</button>
      </form>
      <script>
        history.replaceState({npPage:'${key}'},'')
        window.trusted = 0
        document.querySelector('button').onclick = event => {
          event.preventDefault()
          if (!event.isTrusted) return
          window.trusted++
          fetch('${abort}',{method:'POST',headers:{'X-Nexpoly-Page':history.state.npPage}})
        }
      </script>`)
    return route.abort()
  })
  await page.goto(portal + '/')
  const frame = await (await page.locator('#active').elementHandle()).contentFrame()
  const button = frame.locator('form button[type=submit]')
  const row = {account:{page,frame,key},session,button}
  assert.equal(await stopFromComposer(row),200)
  await button.evaluate(b => { b.removeAttribute('icon'); b.setAttribute('aria-label','停止') })
  status = 401
  await assert.rejects(stopFromComposer(row), /not acknowledged/)
  assert.deepEqual(posts,[[frame.url(),key],[frame.url(),key]])
  await assert.rejects(stopFromComposer({...row,session:'ses_other'}), /Wrong conversation/)
  await assert.rejects(stopFromComposer({...row,account:{page,frame,key:'retired'}}), /Workspace changed/)
  await frame.getByRole('textbox').fill('unfinished draft')
  await assert.rejects(stopFromComposer(row), /draft/)
  // The stream may end before the browser acts. Even with a stale label
  // the submit control is now a send button, never an acceptable stop.
  await frame.getByRole('textbox').fill('')
  await button.evaluate(b => b.setAttribute('icon','arrow-up'))
  await assert.rejects(stopFromComposer(row), {name:'TimeoutError'})
  assert.equal(await frame.evaluate(() => window.trusted),2)
  assert.equal(posts.length,2)
})
