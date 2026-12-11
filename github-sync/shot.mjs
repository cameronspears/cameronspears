// Cross-platform headless Chrome/Chromium screenshot helper (macOS + Linux CI).
// Zero npm dependencies: speaks Chrome DevTools Protocol over Node 22's built-in WebSocket.
// Usage: node github-sync/shot.mjs '<json spec>' <out.png>
import { spawn, execSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';

function findChrome() {
  if (process.env.CHROME_PATH && existsSync(process.env.CHROME_PATH)) {
    return process.env.CHROME_PATH;
  }
  const candidates = [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
  ];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  for (const bin of ['google-chrome', 'chromium', 'chromium-browser']) {
    try {
      const p = execSync(`which ${bin}`, { stdio: ['ignore', 'pipe', 'ignore'] }).toString().trim();
      if (p) return p;
    } catch {}
  }
  throw new Error('No Chrome/Chromium binary found (set CHROME_PATH).');
}

const [specText, out] = process.argv.slice(2);
if (!specText || !out) {
  console.error('Usage: node shot.mjs \'<json spec>\' <out.png>');
  process.exit(1);
}

const spec = { size: [1200, 800], scale: 2, wait: 3500, click: [], ...JSON.parse(specText) };
const [w, h] = spec.size;
const port = 9600 + Math.floor(Math.random() * 200);
const profile = mkdtempSync(path.join(tmpdir(), 'gh-shot-'));
const chromeBin = findChrome();

const chromeArgs = [
  '--headless=new',
  '--no-sandbox',
  '--disable-gpu',
  '--disable-dev-shm-usage',
  `--remote-debugging-port=${port}`,
  `--user-data-dir=${profile}`,
  '--hide-scrollbars',
  '--no-first-run',
  'about:blank',
];

const chrome = spawn(chromeBin, chromeArgs, { stdio: 'ignore' });
const sleep = ms => new Promise(r => setTimeout(r, ms));

try {
  let targets;
  for (let i = 0; i < 60; i++) {
    try {
      targets = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
      if (targets.some(t => t.type === 'page')) break;
    } catch {}
    await sleep(200);
  }
  const pageTarget = targets?.find(t => t.type === 'page');
  if (!pageTarget) throw new Error('Chrome DevTools target did not open');

  const ws = new WebSocket(pageTarget.webSocketDebuggerUrl);
  await new Promise(r => { ws.onopen = r; });

  let id = 0;
  const pending = new Map();
  ws.onmessage = e => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) {
      pending.get(m.id)(m.result ?? m.error);
      pending.delete(m.id);
    }
  };
  const send = (method, params = {}) =>
    new Promise(r => {
      pending.set(++id, r);
      ws.send(JSON.stringify({ id, method, params }));
    });
  const js = async expr =>
    (await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true })).result?.value;

  await send('Emulation.setDeviceMetricsOverride', {
    width: w,
    height: h,
    deviceScaleFactor: spec.scale,
    mobile: false,
  });
  await send('Page.navigate', { url: spec.url });
  await sleep(spec.wait);

  for (const label of spec.click ?? []) {
    const text = typeof label === 'string' ? label : label.text;
    const pause = typeof label === 'string' ? 800 : (label.wait ?? 800);
    await js(`(() => {
      const norm = e => (e.textContent || '').replace(/\\s+/g, ' ').trim();
      const all = [...document.querySelectorAll('button, a, [role=button]')];
      const b = all.find(e => norm(e) === ${JSON.stringify(text)}) || all.find(e => norm(e).includes(${JSON.stringify(text)}));
      if (b) b.click();
    })()`);
    await sleep(pause);
  }

  const clip = spec.clip
    ? { x: spec.clip[0], y: spec.clip[1], width: spec.clip[2], height: spec.clip[3], scale: 1 }
    : { x: 0, y: 0, width: w, height: h, scale: 1 };

  const shot = await send('Page.captureScreenshot', { format: 'png', clip });
  if (!shot?.data) throw new Error('captureScreenshot returned empty data');
  writeFileSync(out, Buffer.from(shot.data, 'base64'));
  ws.close();
} finally {
  chrome.kill('SIGKILL');
  rmSync(profile, { recursive: true, force: true });
}
