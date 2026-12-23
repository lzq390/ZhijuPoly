// Run with --fixture against a disposable Vite server, or --live against the local 9001 development site.
// Live mode accepts a private JSON file {username, password} for an authorized test account.
import assert from 'node:assert/strict';
import { readFile, stat } from 'node:fs/promises';
import { pollBrowser } from './browser-poll.mjs';

const [mode] = process.argv.slice(2);
assert.ok(['--fixture', '--live'].includes(mode), 'Choose --fixture or --live');
const live = mode === '--live';
const base = new URL(process.env.STRUCTURE_BASE_URL || (live ? 'http://127.0.0.1:9001' : 'http://127.0.0.1:5189'));
assert.ok(['localhost', '127.0.0.1'].includes(base.hostname) && base.protocol === 'http:');
assert.ok(!base.username && !base.password && base.pathname === '/' && !base.search && !base.hash);
assert.ok(live ? base.port === '9001' : !['9000', '9001', '9011', '19260', '19261'].includes(base.port),
  'Check the target environment');
const { chromium } = await import(process.env.STRUCTURE_PLAYWRIGHT_MODULE || 'playwright');
const prefix = '/api/v1/assistant/workbench';
const chat = prefix + '/chat/image-stream';
const original = '*CC(C)*';
const candidate = '*CC(O)*';
const questions = [
  '请根据当前重复单元，用一句话解释主链、侧链以及星号连接点的含义。',
  '请把当前重复单元的甲基侧链替换为羟基，保留两个连接点和主链，给我可应用的候选结构。',
  '请推荐并提供前往数据库查询模块的入口，用于查找当前结构已有的物性记录。'
];

function readEvents(body) {
  return body.replaceAll('\r\n', '\n').split(/\n\n+/).flatMap(block => {
    const lines = block.split('\n');
    const event = lines.find(line => line.startsWith('event:'))?.slice(6).trim();
    const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5)).join('\n');
    return event && data ? [{ event, data: JSON.parse(data) }] : [];
  });
}

function fixtureAnswer(question, basis) {
  let text;
  const events = [];
  if (question === questions[0]) {
    text = '碳原子构成主链，甲基是侧链，两端星号表示重复单元连接点。';
  } else if (question === questions[1]) {
    text = '保留主链并用羟基替换甲基侧链。';
    events.push(['action_proposal', { proposal_id: 'fixture-edit', basis_revision: basis,
      requires_confirmation: true, operations: [{ type: 'set_structure', smiles: candidate }], message: text }]);
  } else {
    assert.equal(question, questions[2]);
    text = '可以在数据库查询模块查找已有物性记录。';
    events.push(['navigation', { id: 'fixture-navigation', basis_revision: basis, target: 'databaseQuery', message: text }]);
  }
  return [['token', { content: text }], ...events, ['done', { message: text }]]
    .map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('');
}

async function fixture(route, path) {
  const request = route.request();
  if (path === '/api/v1/auth/session') return route.fulfill({ json: {
    authenticated: true, user: { id: 'fixture-workbench', username: 'fixture-workbench', must_change_password: false },
    session_id: 'fixture-workbench-session', csrf_token: 'fixture-workbench-csrf', account_type: 'member', capabilities: {}
  } });
  if (path === '/api/v1/usage/entitlements') return route.fulfill({ json: { enabled: false } });
  if (path === '/api/v1/structure/standardize-smiles') {
    const { smiles } = request.postDataJSON();
    // The SDK also emits CXSMILES connection labels. Match the platform
    // standardizer for these two fixtures without dropping arbitrary annotations.
    const standardized = ({
      '*CC(C)*': '*CC(*)C', '*CC(O)*': '*CC(*)O',
      '*CC(C)* |$star_e;;;;star_e$|': '*CC(*)C', '*CC(*)C |$star_e;;;star_e;$|': '*CC(*)C',
      '*CC(O)* |$star_e;;;;star_e$|': '*CC(*)O', '*CC(*)O |$star_e;;;star_e;$|': '*CC(*)O'
    })[smiles] ?? smiles;
    return route.fulfill({ json: { input_smiles: smiles, standardized_smiles: standardized, changed: standardized !== smiles, query_time_ms: 0 } });
  }
  if (path === '/api/v1/structure/2d') {
    const substituent = request.postDataJSON().smiles.includes('O') ? 'OH' : 'CH3';
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 32"><path d="M3 28L20 16L38 27M20 16L20 6" fill="none" stroke="black"/><text x="22" y="10" font-size="10">${substituent}</text></svg>`;
    return route.fulfill({ json: { structure_svg: svg } });
  }
  if (path === prefix + '/status') return route.fulfill({ json: {
    enabled: true, configured: true, image: { supported: true, max_files: 2, max_canvas_snapshots: 1,
      max_user_upload_files: 1, max_bytes: 5242880, max_total_bytes: 10485760, accepted_mime_types: ['image/png'] }
  } });
  if (path === chat) {
    const form = await new Response(request.postDataBuffer(), {
      headers: { 'Content-Type': request.headers()['content-type'] }
    }).formData();
    const payload = JSON.parse(form.get('payload'));
    const png = form.get('canvas_image');
    assert.equal(png?.type, 'image/png');
    assert.deepEqual([...new Uint8Array(await png.slice(0, 8).arrayBuffer())], [137, 80, 78, 71, 13, 10, 26, 10]);
    assert.equal(form.has('image'), false, 'No reference image was selected');
    assert.equal(payload.page_context?.type, 'structure_workbench');
    assert.ok(payload.page_context.structure.smiles);
    return route.fulfill({ contentType: 'text/event-stream; charset=utf-8', body: fixtureAnswer(
      payload.messages.at(-1).content, payload.page_context.action_context_revision) });
  }
  return route.fulfill({ status: 404, json: { detail: 'No local fixture for this API' } });
}

async function signIn(page) {
  const file = process.env.STRUCTURE_TEST_ACCOUNT_FILE;
  assert.ok(file, 'Live verification requires STRUCTURE_TEST_ACCOUNT_FILE for an authorized test account');
  assert.equal((await stat(file)).mode & 0o077, 0, 'Use an owner-private credential file');
  const { username, password } = JSON.parse(await readFile(file, 'utf8'));
  assert.ok(typeof username === 'string' && username && typeof password === 'string' && password);
  const login = await page.request.post(new URL('/api/v1/auth/login', base).href, {
    headers: { Origin: base.origin }, data: { username, password }, maxRedirects: 0
  });
  assert.equal(login.status(), 200, 'Development test account login failed');
  const identity = await (await page.request.get(new URL('/api/v1/auth/session', base).href)).json();
  assert.ok(identity.authenticated && identity.account_type === 'member' &&
    identity.user?.username === username && !identity.user.must_change_password,
    'An active test member without a pending password reset is required');
  return { 'X-CSRF-Token': identity.csrf_token, 'X-Session-Context': identity.session_id };
}

// Order-independent fingerprint of this small, acyclic synthetic repeat unit.
// Comparing labeled edges also catches a side-chain oxygen placed on the backbone.
async function graph(waitForInitial) {
  const root = document.querySelector('[data-structure-editor]');
  const sdk = root?.dataset.editorEngine === 'iframe' ? root.querySelector('iframe')?.contentWindow?.ketcher : window.ketcher;
  if (!sdk) return null;
  const ket = JSON.parse(await sdk.getKet());
  const mol = Object.values(ket).find(item => item?.type === 'molecule' && item.atoms?.length);
  if (!mol) return null;
  if (waitForInitial && (mol.atoms.length !== 5 || mol.atoms.filter(atom => atom.label === 'C').length !== 3)) return null;
  const neighbors = mol.atoms.map(() => []);
  for (const bond of mol.bonds) {
    const [a, b] = bond.atoms;
    neighbors[a].push([b, bond.type]);
    neighbors[b].push([a, bond.type]);
  }
  const label = i => mol.atoms[i].label || mol.atoms[i].type;
  return mol.atoms.map((_, i) => [label(i),
    neighbors[i].map(([j, order]) => [label(j), neighbors[j].length, order]).sort()]).sort();
}

const allowedWrites = new Set(['/api/v1/auth/login', '/api/v1/auth/logout', '/api/v1/structure/standardize-smiles',
  '/api/v1/structure/2d', chat]);
const browser = await chromium.launch({ executablePath: process.env.STRUCTURE_CHROMIUM_PATH || undefined,
  args: ['--no-sandbox', '--enable-unsafe-swiftshader'] });
const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, reducedMotion: 'reduce',
  serviceWorkers: 'block' });
const page = await context.newPage();
const blockedWrites = [];
const calls = [];
let sessionHeaders;
try {
  await context.route('**/*', async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== base.origin) return route.abort();
    if (url.pathname.startsWith('/api/')) {
      if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method()) && !allowedWrites.has(url.pathname)) {
        blockedWrites.push(url.pathname);
        return route.abort();
      }
      if (!live) return fixture(route, url.pathname);
    }
    return route.continue();
  });
  if (live) sessionHeaders = await signIn(page);
  await page.goto(new URL('/structure-workbench', base).href);
  await page.locator('[data-structure-editor][data-editor-status="ready"]').waitFor({ timeout: 60_000 });
  const input = page.getByRole('textbox', { name: 'SMILES 输入，自动同步到画板' });
  await input.fill(original);
  const initialGraph = await pollBrowser(page, graph, true);
  await page.locator('.np-sw-smiles').getByRole('status').filter({ hasText: /等待输入|正在校验/ }).waitFor({ state: 'hidden' });
  assert.equal(initialGraph.length, 5);
  await page.getByRole('button', { name: 'AI 助手', exact: true }).click();
  const include = page.getByRole('checkbox', { name: '附带画板二维图（含 SMILES）' });
  assert.equal(await include.isChecked(), false);
  await include.check();
  async function send(question) {
    const response = page.waitForResponse(r => new URL(r.url()).pathname === chat
      && r.request().method() === 'POST', { timeout: 90_000 });
    await page.getByRole('textbox', { name: '发送给结构 AI 助手的消息' }).fill(question);
    await page.getByRole('button', { name: '发送消息', exact: true }).click();
    const r = await response;
    assert.equal(r.status(), 200);
    assert.match(r.headers()['content-type'], /text\/event-stream/);
    const events = readEvents(await r.text());
    assert.ok(!events.some(e => e.event === 'error'), 'Assistant returned a stream error');
    assert.equal(events.at(-1)?.event, 'done');
    assert.ok(events.at(-1).data.message?.trim(), 'Assistant returned an empty final message');
    const answer = page.getByRole('log', { name: '结构助手对话' }).locator('.tg-assistant-message.is-assistant .tg-assistant-markdown').last();
    await answer.filter({ hasText: events.at(-1).data.message }).waitFor();
    calls.push(events.map(e => e.event));
    return events;
  }
  const explanation = await send(questions[0]);
  assert.match(explanation.at(-1).data.message, /甲基|侧链/);
  assert.ok(!explanation.some(e => ['action_proposal', 'navigation'].includes(e.event)));
  const suggestion = await send(questions[1]);
  assert.ok(suggestion.some(e => e.event === 'action_proposal' && e.data.requires_confirmation));
  const card = page.getByTestId('workbench-structure-proposal');
  const oldSmiles = await card.getByTestId('workbench-original-smiles').innerText();
  const newSmiles = await card.getByTestId('workbench-candidate-smiles').innerText();
  assert.ok(oldSmiles && newSmiles && oldSmiles !== newSmiles);
  await card.getByRole('img', { name: '发送时的结构二维图' }).waitFor();
  await card.getByRole('img', { name: '候选结构二维图' }).waitFor();
  assert.deepEqual(await page.evaluate(graph), initialGraph);
  await card.getByRole('button', { name: '应用候选结构' }).click();
  const undo = card.getByRole('button', { name: '撤销此次替换' });
  try {
    await undo.waitFor({ timeout: 15_000 });
  } catch (error) {
    throw new Error(`No undo action after confirmation. Card status: ${await card.getByRole('status').allTextContents()}`, { cause: error });
  }
  const editedGraph = await page.evaluate(graph);
  assert.equal(editedGraph.length, initialGraph.length);
  const oxygen = editedGraph.filter(([atom]) => atom === 'O');
  assert.equal(oxygen.length, 1);
  assert.deepEqual(oxygen[0][1], [['C', 3, 1]], 'Expected a pendant hydroxyl rather than a backbone change');
  await undo.click();
  await card.getByRole('status').filter({ hasText: /撤销|恢复/ }).waitFor();
  assert.deepEqual(await page.evaluate(graph), initialGraph);
  const navigation = await send(questions[2]);
  assert.ok(navigation.some(e => e.event === 'navigation' && e.data.target === 'databaseQuery'));
  assert.equal(new URL(page.url()).pathname, '/structure-workbench');
  await page.getByRole('button', { name: '前往数据库查询' }).click();
  await page.waitForURL(url => url.pathname === '/database-query');
  assert.deepEqual(blockedWrites, [], 'The flow attempted a write outside the assistant, auth or structure endpoints');
  console.log(JSON.stringify({ mode, assistantTurns: calls.length, finalEvents: calls.map(row => row.at(-1)),
    compared: true, applied: true, undoVerified: true, navigation: '/database-query' }));
} finally {
  try {
    if (sessionHeaders) {
      const logout = await page.request.post(new URL('/api/v1/auth/logout', base).href, {
        headers: { Origin: base.origin, ...sessionHeaders }, data: {}, maxRedirects: 0
      });
      assert.ok(logout.ok(), 'Unable to close the test login');
    }
  } finally {
    await browser.close();
  }
}
