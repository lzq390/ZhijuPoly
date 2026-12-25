import assert from "node:assert/strict"
import {randomFillSync} from "node:crypto"
import {readFile} from "node:fs/promises"
import test from "node:test"
import vm from "node:vm"

const script = await readFile(new URL("../m2-browser.js", import.meta.url), "utf8")
const origin = "http://114.214.255.154:9001"

function frame({referrer = origin + "/", entry = "/assistant/", embedded = true} = {}) {
  const requests = [], messages = []
  const location = new URL(entry + "?np_page=fixture", origin)
  location.replace = url => { location.href = new URL(url, location).href }
  const history = {
    state:null, replaceState(state, unused, url) {
      this.state = state
      if (url) location.replace(url)
    }
  }
  history.pushState = history.replaceState
  const env = {
    location, history, URL, Request, Headers, AbortSignal, AbortController, performance,
    document:{referrer, currentScript:{src:origin + "/assistant/_nexpoly/browser.js", dataset:{}},
      documentElement:{style:{}}, addEventListener(){}},
    crypto:{getRandomValues:randomFillSync},
    setInterval(){}, setTimeout(){}, clearTimeout(){}, addEventListener(){}, open(){},
    EventSource:class { constructor(url) { this.url = url } },
    XMLHttpRequest:class {
      open(method, url) { this.url = url }
      setRequestHeader(name, value) { this.header = [name, value] }
    },
    Element:class { setAttribute(){} }, HTMLImageElement:class {}, HTMLMediaElement:class {}, HTMLSourceElement:class {},
    fetch:async(input, options) => {
      requests.push({url:new URL(input.url ?? input, location), headers:new Headers(options?.headers), input})
      return Response.json({authorized:true, valid_until_ms:Date.now()+10_000})
    },
  }
  env.window = env
  env.parent = embedded ? {postMessage:data => messages.push(data)} : env
  vm.runInNewContext(script, env)
  return {env, requests, messages}
}

test("HTTP assistant scopes SDK, history, file, status and streaming requests to its own path", async () => {
  const {env, requests} = frame()
  assert.equal(requests[0].url.pathname, "/assistant/_nexpoly/status")
  assert.match(env.crypto.randomUUID(), /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/)
  env.history.pushState({}, "", "/chat/ses_a")
  assert.equal(env.location.pathname, "/assistant/chat/ses_a")
  assert.equal(env.history.state.npPage, "fixture")
  env.history.replaceState({}, "", "/assistant/")
  assert.equal(env.location.pathname, "/assistant/")
  const req = new Request(origin + "/assistant/openscience-api/session", {method:"POST", body:"fixture data"})
  await env.fetch(req)
  assert.equal(requests.at(-1).input, req)
  await env.fetch("/openscience-api/session?directory=general")
  assert.equal(requests.at(-1).url.href, origin + "/assistant/openscience-api/session?directory=general")
  await env.fetch("/api/workspace-cleanup/list")
  assert.equal(requests.at(-1).url.pathname, "/assistant/api/workspace-cleanup/list")
  for (const request of requests) assert.equal(request.headers.get("X-Nexpoly-Page"), "fixture")
  const stream = new env.EventSource("/openscience-api/global/event")
  assert.equal(stream.url, origin + "/assistant/openscience-api/global/event?np_page=fixture")
  const xhr = new env.XMLHttpRequest()
  xhr.open("GET", "/api/resolve-folder/list")
  assert.equal(xhr.url, origin + "/assistant/api/resolve-folder/list")
  assert.deepEqual(xhr.header, ["X-Nexpoly-Page", "fixture"])
  await env.fetch("http://other.test:9001/openscience-api/session")
  assert.equal(requests.at(-1).headers.has("X-Nexpoly-Page"), false)
})

test("standalone and foreign-parent HTTP frames never start the assistant", () => {
  for (const options of [{embedded:false}, {referrer:"http://other.test/"}, {referrer:""}]) {
    const {env, requests, messages} = frame(options)
    assert.equal(env.location.pathname, "/assistant/_nexpoly/expired")
    assert.deepEqual(requests, [])
    assert.deepEqual(messages, [])
  }
})
