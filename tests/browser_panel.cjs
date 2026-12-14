/* SPDX-License-Identifier: AGPL-3.0-only */
'use strict';

// Run with Node.js, ws, OpenSSL and a Chromium-compatible browser on a Linux host.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {createHash, X509Certificate} = require('node:crypto');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const WebSocket = require('ws');

const repo = path.resolve(__dirname, '..');
const destination = process.argv[2];
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));

async function until(task, timeout = 10000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    try { const result = await task(); if (result) return result; } catch {}
    await delay(80);
  }
  throw new Error('Timed out waiting for the local browser fixture');
}

async function main() {
  const work = await fs.mkdtemp(path.join(os.tmpdir(), 'mudi7-panel-browser-'));
  const fixture = spawn('python3', ['-B', path.join(__dirname, 'panel_fixture.py'), '--port', '0'],
                        {cwd: repo, stdio: ['ignore', 'pipe', 'inherit']});
  let chrome;
  let ws;
  try {
    const stream = readline.createInterface({input: fixture.stdout});
    const startup = await Promise.race([
      new Promise((resolve, reject) => {
        stream.once('line', resolve);
        fixture.once('exit', code => reject(new Error(`Panel fixture exited (${code})`)));
      }),
      delay(7000).then(() => { throw new Error('The local panel fixture did not start'); }),
    ]);
    stream.close();
    const {url, disposable_password: password, certificate} = JSON.parse(startup);
    assert.match(url, /^https:\/\/127\.0\.0\.1:\d+$/);
    const publicKey = new X509Certificate(await fs.readFile(certificate)).publicKey.export({type: 'spki', format: 'der'});
    const pin = createHash('sha256').update(publicKey).digest('base64');
    chrome = spawn(process.env.CHROME_BIN || 'google-chrome', [
      '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
      '--disable-background-networking', '--disable-component-update', '--no-first-run',
      '--no-default-browser-check', `--user-data-dir=${work}`, '--remote-debugging-address=127.0.0.1',
      '--remote-debugging-port=0', `--ignore-certificate-errors-spki-list=${pin}`, 'about:blank',
    ], {stdio: ['ignore', 'ignore', 'ignore']});
    const info = await until(async () => (await fs.readFile(path.join(work, 'DevToolsActivePort'), 'utf8')).split('\n'));
    const target = await until(async () => (await (await fetch(`http://127.0.0.1:${info[0]}/json/list`)).json())
      .find(tab => tab.type === 'page'));
    ws = new WebSocket(target.webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.once('open', resolve); ws.once('error', reject); });
    let next = 0;
    const answers = new Map();
    ws.on('message', buffer => {
      const message = JSON.parse(buffer);
      const waiter = answers.get(message.id);
      if (!waiter) return;
      answers.delete(message.id);
      if (message.error) waiter.reject(new Error(message.error.message));
      else waiter.resolve(message.result);
    });
    function send(method, params = {}) {
      const id = ++next;
      return new Promise((resolve, reject) => {
        answers.set(id, {resolve, reject});
        ws.send(JSON.stringify({id, method, params}));
      });
    }
    async function evaluate(expression) {
      const response = await send('Runtime.evaluate', {expression, returnByValue: true, awaitPromise: true});
      if (response.exceptionDetails) throw new Error(response.exceptionDetails.text);
      return response.result.value;
    }
    async function screenshot(name) {
      if (!destination) return;
      const result = await send('Page.captureScreenshot', {format: 'png', fromSurface: true});
      await fs.mkdir(destination, {recursive: true});
      await fs.writeFile(path.join(destination, name + '.png'), Buffer.from(result.data, 'base64'));
    }
    async function view(name) {
      await evaluate(`location.hash=${JSON.stringify(name)}`);
      await until(() => evaluate(`!document.getElementById('view-${name}').hidden`));
      await evaluate('window.scrollTo(0,0)');
      await delay(150);
    }
    await send('Page.enable');
    await send('Emulation.setLocaleOverride', {locale: 'en-US'});
    await send('Emulation.setTimezoneOverride', {timezoneId: 'UTC'});
    await send('Emulation.setEmulatedMedia', {features: [{name: 'prefers-color-scheme', value: 'light'}]});
    await send('Emulation.setDeviceMetricsOverride', {width: 1280, height: 900, deviceScaleFactor: 1, mobile: false});
    await send('Page.navigate', {url});
    await until(() => evaluate("document.getElementById('sign-in') && !document.getElementById('sign-in').hidden"));
    await evaluate(`document.getElementById('login-password').value=${JSON.stringify(password)};void document.getElementById('login-form').requestSubmit()`);
    await until(() => evaluate("document.getElementById('voice-value').textContent==='Ready'"));
    await screenshot('overview');

    await view('lines');
    await screenshot('sim-lines');
    await evaluate(`{
      const input=document.getElementById('ring-seconds'); input.value=42;
      input.dispatchEvent(new Event('input',{bubbles:true}));
      document.getElementById('line-form').requestSubmit();
    }`);
    await until(() => evaluate("document.getElementById('notice').textContent==='Settings saved.'"));
    const settings = await evaluate("fetch('/api/state').then(r=>r.json()).then(data=>data.settings)");
    assert.equal(settings.incoming_ring_seconds, 42);
    assert.equal(settings.directions.sim2.outgoing, false);

    await view('softphones');
    await evaluate("document.querySelector('#account-lines button').click()");
    await until(() => evaluate("document.getElementById('account-dialog').open"));
    assert.equal(await evaluate("document.getElementById('account-password').type"), 'password');
    await screenshot('softphone-account');
    await evaluate("document.getElementById('show-password').click()");
    assert.equal(await evaluate("document.getElementById('account-password').type"), 'text');
    await evaluate("document.getElementById('account-close').click()");
    await until(() => evaluate("document.getElementById('account-password').value===''"));

    await view('calls');
    await evaluate(`{ const filter=document.getElementById('call-filter');
      filter.value='sim2'; filter.dispatchEvent(new Event('change',{bubbles:true})); }`);
    assert.equal(await evaluate("document.querySelectorAll('#call-rows tr').length"), 1);
    assert.match(await evaluate("document.getElementById('call-rows').textContent"), /SIM 2/);
    await view('diagnostics');
    await evaluate("document.getElementById('run-checks').click()");
    await until(() => evaluate("document.querySelectorAll('#check-results .good').length===4"));
    await screenshot('diagnostics');

    await send('Emulation.setDeviceMetricsOverride', {width: 390, height: 844, deviceScaleFactor: 1, mobile: true});
    await view('overview');
    assert.equal(await evaluate('document.documentElement.scrollWidth'), 390);
    await screenshot('mobile');
    await evaluate("document.getElementById('sign-out').click()");
    await until(() => evaluate("!document.getElementById('sign-in').hidden"));
    assert.equal(await evaluate("document.getElementById('call-rows').children.length"), 0);
    console.log('Browser smoke passed: sign-in, settings, credentials, filtering, diagnostics, mobile layout and sign-out.');
  } finally {
    if (ws) ws.close();
    if (chrome) chrome.kill();
    fixture.kill();
    await delay(500);
    await fs.rm(work, {recursive: true, force: true, maxRetries: 4, retryDelay: 100});
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
