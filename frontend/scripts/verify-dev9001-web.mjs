// Verify the delivered portal bundles in Chromium. Origins are simulated:
// the browser is offline and no request is ever forwarded to a running service.
import assert from 'node:assert/strict';
import { realpath } from 'node:fs/promises';
import { resolve, sep } from 'node:path';
import { parseArgs } from 'node:util';
import { chromium } from 'playwright';

const { values } = parseArgs({ options: {
  root: { type: 'string' }, parent: { type: 'string' }, agent: { type: 'string' },
  'http-dev': { type: 'boolean', default: false }
} });
assert.ok(values.root && values.parent && values.agent, 'Specify --root <dir> --parent <origin> --agent <origin>');
const root = await realpath(values.root);
const { parent, agent } = values;
const httpDev = values['http-dev'];
const agentRoot = httpDev ? '/assistant/' : '/';
for (const value of [parent, agent]) {
  const url = new URL(value);
  assert.ok(value === url.origin && url.port === '9001', 'Expected a 9001 origin');
  assert.equal(url.protocol, httpDev ? 'http:' : 'https:');
  if (httpDev) assert.match(url.hostname, /^\d+\.\d+\.\d+\.\d+$/);
}
assert.equal(parent === agent, httpDev);

const session = { authenticated: true, account_type: 'member',
  user: { id: 'fixture-user', username: 'fixture-member', must_change_password: false },
  session_id: 'fixture-login', csrf_token: 'fixture-csrf' };
const guest = { authenticated: false, user: null, session_id: null, csrf_token: null, capabilities: {} };
const ticket = { ticket: 'fixture-ticket', handoff_id: 'fixture-handoff', exchange_url: agent + agentRoot + '_nexpoly/auth/exchange' };
const ready = { type: 'nexpoly:openscience:ready', handoff_id: ticket.handoff_id, page_context: 'fixture-page' };

// Simulate only the child document's login handshake. The portal must issue
// the current challenge and wait for its matching login-prepared response.
const workspace = `<!doctype html><script>
  let challenge;
  addEventListener('message', ({ origin, source, data }) => {
    if (origin !== ${JSON.stringify(parent)} || source !== parent ||
        data?.page_context !== 'fixture-page' || !data.nonce) return;
    const reply = type => parent.postMessage({ type, nonce: data.nonce, page_context: data.page_context }, origin);
    if (data.type === 'nexpoly:openscience:recheck' && data.freshAuthorization) {
      challenge = data.nonce;
      reply('nexpoly:openscience:verified');
    } else if (data.type === 'nexpoly:openscience:prepare-login' && data.nonce === challenge) {
      document.documentElement.dataset.loginPrepared = 'true';
      reply('nexpoly:openscience:login-prepared');
    }
  });
</script>`;

async function verify(browser, variant, enrolled) {
  const bundle = await realpath(resolve(root, variant));
  const expected = variant === 'isolated' && enrolled;
  const member = { ...session, capabilities: { 'openscience.use': true, 'openscience.private': enrolled } };
  const context = await browser.newContext({ offline: true, serviceWorkers: 'block',
    viewport: { width: 1440, height: 960 }, reducedMotion: 'reduce' });
  context.setDefaultTimeout(12_000);
  let loggedIn = false;
  let tickets = 0;
  let exchanges = 0;
  let frames = 0;
  const violations = [];
  await context.routeWebSocket('**/*', socket => {
    violations.push('Unexpected WebSocket');
    return socket.close();
  });
  await context.route('**/*', async route => {
    const req = route.request();
    const { origin, pathname, port, searchParams } = new URL(req.url());
    try {
      assert.notEqual(port, '9011', 'Attempted to use the shared workspace');
      if (origin === agent && pathname.startsWith(agentRoot)) {
        assert.ok(expected && loggedIn, 'Assistant requested without a permitted login');
        if (pathname === agentRoot + '_nexpoly/auth/exchange') {
          const body = new URLSearchParams(req.postData());
          assert.equal(req.method(), 'POST');
          assert.equal(body.get('ticket'), ticket.ticket);
          assert.equal(body.get('handoff_id'), ticket.handoff_id);
          assert.ok(body.get('browser_id'));
          assert.equal(++exchanges, 1);
          return await route.fulfill({ contentType: 'text/html',
            body: `<script>parent.postMessage(${JSON.stringify(ready)}, ${JSON.stringify(parent)})</script>` });
        }
        assert.equal(pathname, agentRoot);
        assert.equal(searchParams.get('np_page'), ready.page_context);
        assert.equal(++frames, 1);
        return await route.fulfill({ contentType: 'text/html', body: workspace });
      }
      assert.equal(origin, parent, 'Unexpected external dependency');
      if (pathname === '/api/v1/auth/session') {
        assert.equal(req.method(), 'GET');
        return await route.fulfill({ json: loggedIn ? member : guest });
      }
      if (pathname === '/api/v1/auth/login') {
        assert.equal(req.method(), 'POST');
        assert.equal(req.postDataJSON().username, member.user.username);
        loggedIn = true;
        return await route.fulfill({ json: member });
      }
      if (pathname === '/api/v1/openscience/workspace-ticket') {
        assert.ok(expected && loggedIn, 'Unapproved ticket request');
        assert.equal(req.method(), 'POST');
        assert.equal(req.headers()['x-session-context'], member.session_id);
        assert.equal(req.headers()['x-csrf-token'], member.csrf_token);
        assert.equal(++tickets, 1);
        return await route.fulfill({ json: ticket });
      }
      assert.equal(req.method(), 'GET');
      if (pathname.startsWith('/api/')) return await route.fulfill({ status: 404, json: {} });
      const file = await realpath(resolve(bundle, ['/', '/research-tools'].includes(pathname)
        ? 'index.html' : '.' + decodeURIComponent(pathname)));
      assert.ok(file.startsWith(bundle + sep), 'Asset outside bundle');
      return await route.fulfill({ path: file });
    } catch (error) {
      violations.push(error.message);
      await route.abort().catch(() => {});
    }
  });
  const page = await context.newPage();
  page.on('pageerror', error => violations.push(error.message));
  try {
    // A non-assistant page distinguishes login preload from opening the workspace.
    await page.goto(parent + '/research-tools');
    if (httpDev) assert.equal(await page.evaluate(() => window.isSecureContext), false);
    const sidebar = page.locator('.np-sidebar-desktop');
    await sidebar.getByRole('button', { name: '游客账号菜单', exact: true }).click();
    await page.getByRole('menuitem', { name: '登录', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: '登录工作空间' });
    await dialog.getByLabel('用户名', { exact: true }).fill(member.user.username);
    await dialog.getByLabel('密码', { exact: true }).fill('fixture-only');
    await dialog.getByRole('button', { name: '登录', exact: true }).click();
    const signedIn = sidebar.getByRole('button', { name: '账号菜单：' + member.user.username, exact: true });
    await signedIn.waitFor();
    assert.equal(loggedIn, true);
    assert.equal(new URL(page.url()).pathname, '/research-tools');
    if (expected) {
      await page.frameLocator('iframe').locator('html[data-login-prepared="true"]').waitFor({ state: 'attached' });
      await page.evaluate(() => document.addEventListener('nexpoly:workspace-entry-authorized',
        () => document.documentElement.dataset.workspaceEntered = 'yes', { once: true }));
      await sidebar.getByRole('button', { name: '智能助手', exact: true }).click();
      await page.locator('html[data-workspace-entered=yes]').waitFor({ state: 'attached' });
      assert.equal(await page.locator('iframe').count(), 1);
    } else {
      assert.equal(await page.locator('iframe').count(), 0);
      await page.goto(parent + '/');
      await page.getByRole('heading', { name: '个人工作区暂未开放' }).waitFor();
      assert.equal(await page.locator('iframe').count(), 0);
    }
    assert.deepEqual([tickets, exchanges, frames], expected ? [1, 1, 1] : [0, 0, 0]);
    return { variant, enrolled, tickets, exchanges, frames };
  } finally {
    await context.close();
    assert.deepEqual(violations, [], `${variant} enrolled=${enrolled}: ${violations.join(', ')}`);
  }
}

const browser = await chromium.launch({ args: ['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'] });
try {
  const cases = [];
  for (const variant of ['isolated', 'closed', 'rollback']) {
    for (const enrolled of [false, true]) cases.push(await verify(browser, variant, enrolled));
  }
  console.log(JSON.stringify({ offline: true, cases }));
} finally {
  await browser.close();
}
