import assert from 'node:assert/strict'
import {agent, assistantPath, chatPath} from './origins.mjs'

// The SDK reuses its submit control for sending and stopping. Keep the
// state predicate on the Playwright locator until the actual click.
const stopping = [
  'button[type=submit][icon=stop]',
  'button[type=submit]:not([icon]):is([aria-label="stop" i],[aria-label="停止"])',
].join(',')

export async function stopFromComposer({account:{page,frame,key}, session, button}) {
  assert.ok(key && /^ses_[A-Za-z0-9_-]+$/.test(session))
  const pathname = chatPath(session)
  const url = new URL(frame.url())
  assert.ok(url.origin === agent && url.pathname === pathname, 'Wrong conversation for stop')
  const stop = button.and(frame.locator(stopping))
  assert.ok(await stop.evaluate((control, {key,pathname}) => {
    const editor = control.form?.querySelector('[data-component="prompt-input"][role=textbox][contenteditable=true]')
    return location.pathname === pathname && history.state?.npPage === key && editor && !editor.innerText.trim()
  }, {key,pathname}, {timeout:4000}), 'Workspace changed or composer contains a draft')

  // Only accept a request started during this action, from this frame.
  // A late response, redirect, completed stream or revoked grant cannot
  // satisfy the check. Never send an abort directly or repeat a click.
  const matching = new Set()
  const remember = request => {
    if (request.method() !== 'POST' || request.redirectedFrom() || request.serviceWorker() ||
        request.frame() !== frame || assistantPath(new URL(request.url())) !== '/openscience-api/session/' + session + '/abort') return
    matching.add(request)
  }
  page.on('request', remember)
  try {
    const [response] = await Promise.all([
      page.waitForResponse(r => matching.has(r.request()), {timeout:8000}),
      stop.click({timeout:3000}),
    ])
    assert.equal(matching.size, 1, 'Unexpected duplicate stop request')
    assert.ok(response.request().headers()['x-nexpoly-page'] === key, 'Missing current workspace grant')
    assert.equal(response.status(), 200, 'Workspace stop was not acknowledged')
    return response.status()
  } finally {
    page.off('request', remember)
  }
}
