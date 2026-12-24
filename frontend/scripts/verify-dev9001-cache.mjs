// Linux-only offline check. Start a fresh network namespace even on a development
// host with a live 9001. No Playwright request routing: Chromium must use cache.
import assert from 'node:assert/strict';
import { execFileSync, spawn } from 'node:child_process';
import { createHash, X509Certificate } from 'node:crypto';
import { once } from 'node:events';
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readlinkSync, realpathSync,
  rmSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { setTimeout as delay } from 'node:timers/promises';
import { createServer } from 'node:http';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';

const ns = readlinkSync('/proc/self/ns/net');
const script = fileURLToPath(import.meta.url);
if (process.argv.length === 3) {
  const source = realpathSync(process.argv[2]);
  const scratch = mkdtempSync(resolve(tmpdir(), 'portal-entries-'));
  try {
    // Reproduce a packaging tool normalizing the mtime of equal-sized entries.
    // Bind private copies over the original read-only files only inside the namespace.
    const entries = ['isolated', 'closed', 'rollback'].flatMap(variant => {
      const entry = resolve(scratch, variant);
      copyFileSync(resolve(source, variant, 'index.html'), entry);
      utimesSync(entry, 1700000000, 1700000000);
      return ['--ro-bind', entry, resolve('/tmp/bundles', variant, 'index.html')];
    });
    execFileSync('bwrap', ['--unshare-net', '--die-with-parent', '--ro-bind', '/', '/', '--dev', '/dev',
      '--proc', '/proc', '--tmpfs', '/tmp', '--tmpfs', '/run', '--ro-bind', source, '/tmp/bundles',
      ...entries, '--', process.execPath, script, '--inside', ns], { stdio: 'inherit' });
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
  process.exit(0);
}
assert.equal(process.argv[2], '--inside');
assert.match(process.argv[3], /^net:\[\d+\]$/);
assert.notEqual(ns, process.argv[3]);
const interfaces = readFileSync('/proc/net/dev', 'utf8').trim().split('\n').slice(2).map(x => x.split(':')[0].trim());
assert.deepEqual(interfaces, ['lo']);
for (const key of Object.keys(process.env)) if (/proxy/i.test(key)) delete process.env[key];
const app = 'https://app.dev.test:9001';
const agent = 'https://agent.dev.test:9001';
const manifest = JSON.parse(readFileSync('/tmp/bundles/manifest.json', 'utf8'));
assert.deepEqual([manifest.parent, manifest.agent], [app, agent]);
const root = '/run/dev9001';
const edge = fileURLToPath(new URL('../../ops/openscience-per-user-dev/dev9001/edge.py', import.meta.url));
mkdirSync(root + '/tls', { recursive: true, mode: 0o700 });
execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=app.dev.test',
  '-addext', 'subjectAltName=DNS:app.dev.test,DNS:agent.dev.test', '-keyout', root + '/tls/key.pem',
  '-out', root + '/tls/fullchain.pem'], { stdio: 'pipe' });
const key = new X509Certificate(readFileSync(root + '/tls/fullchain.pem')).publicKey;
const pin = createHash('sha256').update(key.export({ format: 'der', type: 'spki' })).digest('base64');
const member = { authenticated: true, account_type: 'member', user: { id: 'fixture-user', username: 'fixture-member',
  must_change_password: false }, session_id: 'fixture-login', csrf_token: 'fixture-csrf',
  capabilities: { 'openscience.use': true, 'openscience.private': false } };
const api = createServer((req, res) => {
  const session = req.url === '/api/v1/auth/session' && req.method === 'GET';
  res.writeHead(session ? 200 : 404, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(session ? member : {}));
});
api.listen(root + '/platform.sock');
await once(api, 'listening');
let browser;
const attempts = [];
const cases = [];
const transitions = [];
try {
  browser = await chromium.launch({ args: ['--no-proxy-server', '--disable-background-networking',
    '--ignore-certificate-errors-spki-list=' + pin,
    '--host-resolver-rules=MAP app.dev.test 127.0.0.1,MAP agent.dev.test 127.0.0.1,MAP * ~NOTFOUND'] });
  const context = await browser.newContext({ serviceWorkers: 'block', viewport: { width: 1440, height: 960 } });
  context.setDefaultTimeout(8000);
  context.on('request', request => {
    const url = new URL(request.url());
    if (url.origin !== app || url.pathname.includes('workspace-ticket')) attempts.push(url.origin + url.pathname);
  });
  context.on('response', response => {
    const url = new URL(response.url());
    if (url.pathname.startsWith('/assets/') && response.status() >= 400) attempts.push(url.pathname);
  });
  const page = await context.newPage();
  page.on('pageerror', error => attempts.push(error.message));
  const cdp = await context.newCDPSession(page);
  const cached = new Set();
  await cdp.send('Network.enable');
  cdp.on('Network.requestServedFromCache', e => cached.add(e.requestId));
  cdp.on('Network.responseReceived', e => { if (e.response.fromDiskCache) cached.add(e.requestId); });
  for (const variant of ['rollback', 'closed', 'isolated', 'rollback', 'isolated', 'closed', 'rollback']) {
    const config = execFileSync('python3', ['-B', edge, '--parent', app, '--agent', agent, '--variant', variant],
      { encoding: 'utf8' }).replaceAll('/srv/dev9001/www', '/tmp/bundles');
    writeFileSync(root + '/nginx.conf', config);
    assert.ok(!existsSync('/tmp/dev9001.pid'));
    const server = spawn('nginx', ['-e', 'stderr', '-c', root + '/nginx.conf', '-g', 'daemon off; master_process off;'],
      { stdio: 'inherit' });
    const done = once(server, 'exit');
    try {
      for (let n = 0; n < 150 && !existsSync('/tmp/dev9001.pid') && server.exitCode === null; n++) await delay(20);
      assert.equal(Number(readFileSync('/tmp/dev9001.pid', 'utf8')), server.pid);
      const index = readFileSync(resolve('/tmp/bundles', variant, 'index.html'), 'utf8');
      const entry = index.match(/src="(\/assets\/index-[^"]+\.js)"/)[1];
      const previous = cases.at(-1);
      if (previous) {
        // Keep the old document alive through the switch. Require the new image
        // to serve the previous tab's lazy chunk even on a cold browser cache.
        await cdp.send('Network.setCacheDisabled', { cacheDisabled: true });
        const [chunk] = await Promise.all([
          page.waitForResponse(r => /\/assets\/StructureWorkbenchPage-[\w-]+\.js$/.test(r.url())),
          page.evaluate(() => {
            history.pushState({}, '', '/structure-workbench');
            dispatchEvent(new PopStateEvent('popstate'));
          })
        ]);
        assert.equal(chunk.status(), 200);
        await page.locator('[data-structure-editor][data-editor-status="ready"]').waitFor({ timeout: 30_000 });
        assert.equal(await page.locator('script[type=module]').first().getAttribute('src'), previous.entry);
        assert.equal(await page.locator('iframe').count(), 0);
        transitions.push({ from: previous.variant, to: variant, chunk: new URL(chunk.url()).pathname });
        await cdp.send('Network.setCacheDisabled', { cacheDisabled: false });
      }
      for (let i = 0; i < 2; i++) {
        const initial = cached.size;
        const response = await page.goto(app + '/', { waitUntil: 'load' });
        assert.equal(response.status(), 200);
        assert.equal(response.headers()['cache-control'], 'no-store');
        assert.equal(response.headers().etag, undefined);
        assert.equal(response.headers()['content-security-policy'].includes(agent), variant === 'isolated');
        assert.equal(await page.locator('script[type=module]').first().getAttribute('src'), entry);
        await page.getByRole('heading', { name: '个人工作区暂未开放' }).waitFor();
        assert.equal(await page.locator('iframe').count(), 0);
        const hits = cached.size - initial;
        if (i === 1) assert.ok(hits > 0, 'Expected real cache reuse');
        cases.push({ variant, repeat: i === 1, entry, hits });
      }
    } finally {
      server.kill('SIGTERM');
      await done;
    }
  }
  assert.deepEqual(attempts, []);
  console.log(JSON.stringify({ isolatedNetwork: true, cases, transitions, attempts }));
} finally {
  await browser?.close();
  api.close();
}
