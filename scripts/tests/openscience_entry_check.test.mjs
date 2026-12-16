import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";
import {test} from "node:test";

const script = await readFile(new URL("../../ops/openscience-per-user-dev/m2-browser.js",import.meta.url),"utf8");
const origin = "https://portal.test";
const tick = () => new Promise(done => setImmediate(done));
async function workbench(enabled = true) {
  const requests = [], messages = [], listeners = new Map(), domListeners = new Map();
  let wall = 100000, timeoutID = 0;
  const parent = {postMessage:(data,target) => { assert.equal(target,origin); messages.push(data); }};
  const location = new URL("https://agent.test/chat/previous?np_page=opaque-page");
  location.replace = next => { location.href = new URL(next,location).href; };
  const history = {state:null,replaceState(state,unused,url) { this.state = state; if (url) location.replace(url); }};
  history.pushState = history.replaceState;
  const document = {referrer:origin+"/",hidden:false,documentElement:{style:{}},
    currentScript:{dataset:{npPhasedEntry:enabled?"1":undefined}},addEventListener:(k,f)=>domListeners.set(k,f)};
  const env = {
    document, location, history, parent, fetch:(url,init) => new Promise(resolve => requests.push({url,init,resolve})),
    setTimeout:()=>++timeoutID,clearTimeout(){},setInterval(){},open(){},URL,Request,Headers,AbortSignal,AbortController,
    Date:class extends Date { static now() { return wall; } }, performance:{now:()=>wall},
    XMLHttpRequest:class { open(){} },HTMLImageElement:class {}, HTMLMediaElement:class {}, HTMLSourceElement:class {},
    Element:class { setAttribute(){} },PopStateEvent:class {},dispatchEvent(){},addEventListener:(k,f)=>listeners.set(k,f),
  };
  env.window = env;
  vm.runInNewContext(script,env);
  const finish = async (r,status=200,until=wall+30000) => {
    r.resolve({status,ok:status===200,json:async()=>({authorized:true,valid_until_ms:until})});
    await tick();
  };
  await finish(requests[0]);
  const send = (type,nonce,override={}) => listeners.get("message")({source:parent,origin,
    data:{type:"nexpoly:openscience:"+type,nonce,page_context:"opaque-page",returnHome:true},...override});
  return {requests,messages,send,location,document,finish,focus:()=>listeners.get("focus")(),
    advance:ms=>{wall+=ms;}, visibility:hidden=>{document.hidden=hidden;domListeners.get("visibilitychange")();}};
}
const checked = r => r.init.headers["X-Nexpoly-Entry-Check"] === "1";
const verified = b => b.messages.filter(m=>m.type==="nexpoly:openscience:verified").map(m=>m.nonce);

test("focus belongs to a visible editor in this committed, unexpired home entry", async () => {
  const b=await workbench();
  let focused=0, modal=false;
  const editor={closest:()=>null, contains:el=>el===editor, focus:()=>{focused++;},
    getBoundingClientRect:()=>({x:0,y:0,width:100,height:50})};
  const body={};
  Object.assign(b.document,{activeElement:body,body,querySelector:()=>editor,elementFromPoint:()=>editor,
    querySelectorAll:()=>modal ? [{getClientRects:()=>[{}]}] : []});
  b.send("prepare-entry","a"); await b.finish(b.requests.at(-1));
  b.send("focus-editor","a"); assert.equal(focused,0);
  b.send("commit-entry","a");
  b.send("focus-editor","previous"); assert.equal(focused,0);
  b.send("focus-editor","a"); b.send("focus-editor","a"); assert.equal(focused,1);
  b.send("commit-entry","b"); await b.finish(b.requests.at(-1)); modal=true;
  b.send("focus-editor","b"); assert.equal(focused,1); modal=false;
  b.send("commit-entry","c"); await b.finish(b.requests.at(-1)); b.advance(30001);
  b.send("focus-editor","c"); assert.equal(focused,1);
  b.send("commit-entry","restored"); await b.finish(b.requests.at(-1));
  b.visibility(true); b.visibility(false); await b.finish(b.requests.at(-1));
  b.send("focus-editor","restored"); assert.equal(focused,1);
});

test("prepare validates only this click and commit alone reveals or navigates", async () => {
  const b = await workbench();
  b.send("prepare-entry","n1"); assert.ok(checked(b.requests.at(-1)));
  const prepare = b.requests.at(-1);
  b.focus(); assert.equal(checked(b.requests.at(-1)),false);
  b.send("commit-entry","n1");
  await b.finish(b.requests.at(-1));
  assert.deepEqual(verified(b),[]); assert.equal(b.location.pathname,"/chat/previous");
  await b.finish(prepare); assert.deepEqual(verified(b),["n1"]); assert.equal(b.location.pathname,"/");
  b.send("commit-entry","n1"); assert.equal(b.requests.length,3); assert.deepEqual(verified(b),["n1"]);
});

test("a completed prepare stays private until commit, stale grants require another forced check", async () => {
  const b = await workbench();
  b.send("prepare-entry","n1"); await b.finish(b.requests.at(-1),200,100100);
  assert.deepEqual(verified(b),[]); assert.equal(b.location.pathname,"/chat/previous");
  b.advance(150); b.send("commit-entry","n1");
  const retry = b.requests.at(-1); assert.ok(checked(retry)); assert.equal(b.requests.length,3);
  await b.finish(retry); assert.deepEqual(verified(b),["n1"]);
  b.send("commit-entry","n2"); assert.ok(checked(b.requests.at(-1)));
  await b.finish(b.requests.at(-1)); assert.deepEqual(verified(b),["n1","n2"]);
});

test("commit consumes a ready grant immediately and retries a failed prepare once", async () => {
  const b = await workbench();
  b.send("prepare-entry","a"); await b.finish(b.requests.at(-1));
  assert.deepEqual(verified(b),[]); assert.equal(b.location.pathname,"/chat/previous");
  b.send("commit-entry","a");
  assert.deepEqual(verified(b),["a"]); assert.equal(b.requests.length,2);
  assert.equal(b.messages.at(-1).phased_entry_check,true);
  assert.equal(b.messages.at(-1).valid_until_ms,120000);
  b.send("prepare-entry","b"); await b.finish(b.requests.at(-1),503);
  b.send("commit-entry","b"); assert.equal(b.requests.length,4); assert.ok(checked(b.requests.at(-1)));
  await b.finish(b.requests.at(-1),503); assert.equal(b.location.pathname,"/_nexpoly/expired");
  assert.deepEqual(verified(b),["a"]);
});

test("source, identity, cancellation, inactive documents and 401s invalidate pending checks", async () => {
  const b = await workbench();
  b.send("prepare-entry","alien",{source:{}});
  b.send("prepare-entry","alien",{origin:"https://unrelated.test"});
  b.send("prepare-entry","alien",{data:{type:"nexpoly:openscience:prepare-entry",nonce:"x",page_context:"other"}});
  assert.equal(b.requests.length,1);
  b.send("prepare-entry","a"); const a=b.requests.at(-1);
  b.send("prepare-entry","b"); const firstB=b.requests.at(-1);
  b.send("commit-entry","a"); assert.ok(a.init.signal.aborted);
  await b.finish(a); assert.deepEqual(verified(b),[]);
  b.send("cancel-entry","b"); b.send("commit-entry","b"); assert.ok(firstB.init.signal.aborted);
  await b.finish(firstB); assert.deepEqual(verified(b),[]); assert.equal(b.requests.length,3);
  b.send("prepare-entry","c"); const c=b.requests.at(-1);
  b.visibility(true); b.send("commit-entry","c"); assert.ok(c.init.signal.aborted);
  await b.finish(c); assert.deepEqual(verified(b),[]);
  b.visibility(false); const normal=b.requests.at(-1); assert.equal(checked(normal),false);
  b.send("commit-entry","c"); const committed=b.requests.at(-1); assert.ok(checked(committed));
  await b.finish(normal,401); await b.finish(committed);
  assert.equal(b.location.pathname,"/_nexpoly/expired"); assert.deepEqual(verified(b),[]);
});

test("a disabled trial ignores phased commands and retains the existing single recheck", async () => {
  const b = await workbench(false);
  b.send("prepare-entry","a"); b.send("commit-entry","a"); assert.equal(b.requests.length,1);
  b.send("recheck","legacy"); await b.finish(b.requests.at(-1));
  assert.deepEqual(verified(b),["legacy"]);
  assert.equal(b.messages.at(-1).valid_until_ms,undefined);
  assert.equal(b.messages.at(-1).phased_entry_check,undefined);
  const supported = await workbench();
  supported.send("recheck","login"); await supported.finish(supported.requests.at(-1));
  assert.equal(supported.messages.at(-1).phased_entry_check,true);
  assert.equal(supported.messages.at(-1).valid_until_ms,undefined);
});
