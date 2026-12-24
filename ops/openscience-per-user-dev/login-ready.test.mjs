import assert from "node:assert/strict"
import {readFile} from "node:fs/promises"
import {test} from "node:test"
import {runInNewContext} from "node:vm"

const source = await readFile(new URL("login-ready.js", import.meta.url), "utf8")
const origin = "https://portal.test", page = "private-page"

function fixture() {
  let tick = 0, listen, observe, editor = false
  const requests = [], replies = []
  const window = {performance:{timeOrigin:1000, now:() => ++tick}}
  const parent = {postMessage:(event, target) => {
    assert.equal(target,origin)
    replies.push({...event})
  }}
  const document = {querySelectorAll:() => editor ? [{isContentEditable:true, closest:() => null}] : []}
  class MutationObserver {
    constructor(callback) {this.callback = callback}
    observe() {observe = this.callback}
    disconnect() {observe = undefined}
  }
  const fetch = (url,init) => new Promise(resolve => requests.push({url,init,resolve}))
  runInNewContext(source, {window, parent, document, fetch, MutationObserver, URL,
    location:{origin:"https://assistant.test"},history:{state:{npPage:page,npParent:origin}},
    addEventListener:(type,callback) => {assert.equal(type,"message"); listen=callback},
    AbortController, setTimeout, clearTimeout})
  return {
    window, requests, replies,
    ask:(nonce,from=origin) => listen({source:parent,origin:from,
      data:{type:"nexpoly:openscience:prepare-login", page_context:page, nonce}}),
    ready() {editor=true; observe?.()},
  }
}

test("a dedicated history read and a live editor are both required before publishing anonymous login timing",async () => {
  const f = fixture()
  await f.ask("foreign","https://foreign.test")
  assert.equal(f.requests.length,0)
  const pending = f.ask("login")
  const [{url,init,resolve}] = f.requests
  assert.equal(url.pathname,"/openscience-api/session")
  assert.equal(url.searchParams.get("directory"),"/openscience/files/general")
  assert.equal(init.headers["X-Nexpoly-Login-History"],"1")
  assert.equal(init.priority,"high")
  assert.equal(init.redirect,"error")
  assert.equal(init.cache,"no-store")
  resolve({ok:true,json:async () => []})
  await new Promise(done=>setImmediate(done))
  assert.equal(f.window.__npLoginTiming,undefined)
  assert.equal(f.replies.length,0)
  f.ready()
  await pending
  assert.deepEqual({...f.window.__npLoginTiming},{prepare:1001,fetch:1002,headers:1003,history:1004,editor:1005,posted:1006})
  assert.deepEqual(f.replies,[{type:"nexpoly:openscience:login-prepared",page_context:page,nonce:"login"}])
  const next = f.ask("other")
  assert.equal(f.window.__npLoginTiming,undefined)
  f.requests[1].resolve({ok:true,json:async () => ({})})
  await next
  assert.equal(f.replies.at(-1).type,"nexpoly:openscience:login-unavailable")
  assert.equal(f.window.__npLoginTiming,undefined)
})

test("a superseded read cannot publish a timestamp over the current preparation",async () => {
  const f=fixture()
  f.ready()
  const old=f.ask("old"), latest=f.ask("latest")
  assert.ok(f.requests[0].init.signal.aborted)
  f.requests[1].resolve({ok:true,json:async () => []})
  await latest
  const current=f.window.__npLoginTiming
  assert.ok(current)
  f.requests[0].resolve({ok:true,json:async () => []})
  await old
  assert.equal(f.window.__npLoginTiming,current)
  assert.deepEqual(f.replies,[{type:"nexpoly:openscience:login-prepared",page_context:page,nonce:"latest"}])
})
