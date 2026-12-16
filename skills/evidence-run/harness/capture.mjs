// capture.mjs — record flows as evidence-run/v1 fragments.
//
// Copy this file into a scratch directory OUTSIDE the repository under test, install
// Playwright there (`npm i playwright`), and import it from your own driver script:
//
//   import { openRun } from './capture.mjs';
//   const run = await openRun({ outDir: EV_DIR, baseURL: 'https://app.local', run: 1 });
//   const f = await run.flow({ id: 'f1-apply-code', title: 'Apply a code', actor: 'Shopper',
//                              touches: ['app/Discounts/**'] });
//   await f.page.goto('/cart');
//   await f.step('Cart before a code', { observed: 'Total $120.00' });
//   ...
//   await f.finish();
//   await run.close();       // writes EV_DIR/runs/<n>/fragments/<flow>.json
//
// Then `python3 render.py assemble EV_DIR` folds the fragments into EV_DIR/evidence.json
// (run 1) or EV_DIR/runs/<n>/rerun.json (a surgical run, for `rerun.py merge`).
//
// What it records, per flow: one browser context with video on; a full-page screenshot per
// step; every non-GET request and every response of 400 or more since the previous step, as
// an `http` evidence item tied to that step. API-only flows use `f.http(...)` and need no
// browser. Credentials never reach disk: secret headers are dropped at capture, and render
// and lint redact and refuse anything that slips through.
//
// It never signs in for you. Sign in the way the run's `env.auth` will say you did.

import fs from 'node:fs';
import path from 'node:path';

const SECRET_HEADERS = new Set([
  'authorization', 'proxy-authorization', 'cookie', 'set-cookie',
  'x-api-key', 'x-auth-token', 'x-csrf-token', 'x-xsrf-token',
]);
const KEEP_HEADERS = new Set(['content-type', 'accept', 'location', 'retry-after', 'x-request-id']);
const MAX_BODY = 20_000;

function headersFor(h) {
  const out = {};
  for (const [k, v] of Object.entries(h || {})) {
    const key = k.toLowerCase();
    if (SECRET_HEADERS.has(key)) out[key] = '[REDACTED]';
    else if (KEEP_HEADERS.has(key)) out[key] = v;
  }
  return out;
}

function bodyFor(text) {
  if (text == null || text === '') return undefined;
  if (text.length > MAX_BODY) text = text.slice(0, MAX_BODY) + `… [${text.length - MAX_BODY} more characters]`;
  try { return JSON.parse(text); } catch { return text; }
}

const pad = (n) => String(n).padStart(2, '0');

export async function openRun({
  outDir,
  baseURL,
  viewport = { width: 1440, height: 900 },
  run = 1,
  startId,
  headless = true,
  storageState,
  logNetwork = (req, res) => req.method() !== 'GET' || (res && res.status() >= 400),
} = {}) {
  if (!outDir) throw new Error('openRun: outDir is required');
  // One evidence directory per change, shared by every run: run N's files sit beside run 1's,
  // so the merged document can cite both. Run 1's names are plain; later runs prefix rN-.
  const fragDir = path.join('runs', String(run), 'fragments');
  const prefix = run > 1 ? `r${run}-` : '';
  for (const d of ['shots', 'video', fragDir, 'video/.tmp']) fs.mkdirSync(path.join(outDir, d), { recursive: true });

  // Evidence ids are global to the document and never reused across runs. A surgical re-run's
  // planner writes .next-evidence-id so the new items continue the old numbering.
  const idFile = path.join(outDir, '.next-evidence-id');
  let nextId = startId ?? (fs.existsSync(idFile) ? Number(fs.readFileSync(idFile, 'utf8')) : 1);
  const newId = () => `E-${nextId++}`;

  let browser;
  const ensureBrowser = async () => {
    if (!browser) {
      const { chromium } = await import('playwright');
      browser = await chromium.launch({ headless });
    }
    return browser;
  };

  const fragments = [];

  async function flow({ id, title, actor, mode = 'ui', touches = [], stubs = [], label, note }) {
    if (!/^[a-z0-9][a-z0-9-]*$/.test(id)) throw new Error(`flow id ${id} must be kebab-case`);
    const evidence = [];
    const flowDoc = { id, title, mode, run, touches, ...(label && { label }), ...(actor && { actor }), ...(stubs.length && { stubs }), ...(note && { note }) };
    let stepNo = 0;
    let pending = [];
    // A response's body is read asynchronously, so a capture can still be in flight when the
    // next step fires. Each step waits for them, or a call lands on the step after its own.
    let inflight = [];
    let context, page;

    if (mode === 'ui') {
      const b = await ensureBrowser();
      context = await b.newContext({
        baseURL, viewport, storageState,
        recordVideo: { dir: path.join(outDir, 'video/.tmp'), size: viewport },
      });
      page = await context.newPage();
      page.on('response', (res) => { inflight.push(capture(res)); });
      const capture = async (res) => {
        const req = res.request();
        if (!logNetwork(req, res)) return;
        let resBody;
        try { resBody = bodyFor(await res.text()); } catch { /* body gone after navigation */ }
        pending.push({
          method: req.method(), url: req.url(), status: res.status(),
          request: { headers: headersFor(await req.allHeaders().catch(() => ({}))), body: bodyFor(req.postData()) },
          response: { headers: headersFor(await res.allHeaders().catch(() => ({}))), body: resBody },
        });
      };
    }

    const settle = async () => {
      const waiting = inflight;
      inflight = [];
      await Promise.allSettled(waiting);
    };

    const flushHttp = (step, stubbed, stub) => {
      for (const h of pending) {
        evidence.push({
          id: newId(), kind: 'http', flow: id, step, run,
          caption: `${h.method} ${new URL(h.url).pathname} → ${h.status}`,
          observed: `HTTP ${h.status}`,
          http: h,
          ...(stubbed && { stubbed: true, stub }),
        });
      }
      pending = [];
    };

    return {
      id,
      page,
      context,

      // Screenshot the page as it is now, and attach the calls made since the last step.
      async step(caption, { observed, stub, fullPage = true } = {}) {
        stepNo += 1;
        if (page) await page.waitForLoadState('networkidle').catch(() => {});
        await settle();
        flushHttp(stepNo, Boolean(stub), stub);
        if (page) {
          const file = `shots/${prefix}${id}-${pad(stepNo)}.png`;
          await page.screenshot({ path: path.join(outDir, file), fullPage });
          evidence.push({
            id: newId(), kind: 'screenshot', flow: id, step: stepNo, run, caption, file,
            ...(observed && { observed }), ...(stub && { stubbed: true, stub }),
          });
        } else {
          evidence.push({ id: newId(), kind: 'note', flow: id, step: stepNo, run, caption, ...(observed && { observed }) });
        }
        return evidence[evidence.length - 1].id;
      },

      // An API call made directly (API mode, or a call the UI offers no control for).
      async http(method, url, { headers = {}, body, caption, observed, stub } = {}) {
        stepNo += 1;
        const full = new URL(url, baseURL).toString();
        const started = Date.now();
        const res = await fetch(full, {
          method, headers: { 'content-type': 'application/json', ...headers },
          body: body === undefined ? undefined : typeof body === 'string' ? body : JSON.stringify(body),
        });
        const text = await res.text();
        const item = {
          id: newId(), kind: 'http', flow: id, step: stepNo, run,
          caption: caption || `${method} ${new URL(full).pathname}`,
          observed: observed || `HTTP ${res.status}`,
          http: {
            method, url: full, status: res.status, duration_ms: Date.now() - started,
            request: { headers: headersFor({ 'content-type': 'application/json', ...headers }), body },
            response: { headers: headersFor(Object.fromEntries(res.headers)), body: bodyFor(text) },
          },
          ...(stub && { stubbed: true, stub }),
        };
        evidence.push(item);
        return { status: res.status, body: bodyFor(text), id: item.id };
      },

      // Anything else worth keeping: a DB read, log lines, a CLI run. `kind` is db, log or cli
      // and `block` is that kind's block as the contract defines it.
      record(kind, caption, block, { observed, step, stub } = {}) {
        const item = {
          id: newId(), kind, flow: id, step: step ?? Math.max(stepNo, 1), run, caption,
          ...(observed && { observed }), [kind]: block, ...(stub && { stubbed: true, stub }),
        };
        evidence.push(item);
        return item.id;
      },

      async finish() {
        await settle();
        flushHttp(Math.max(stepNo, 1));
        if (context) {
          const video = page.video();
          await context.close();
          if (video) {
            const file = `video/${prefix}${id}.webm`;
            await video.saveAs(path.join(outDir, file));
            await video.delete().catch(() => {});
            const vid = newId();
            evidence.push({ id: vid, kind: 'video', flow: id, run, caption: `Recording of ${title}`, file });
            flowDoc.video = vid;
          }
        }
        const frag = { flow: flowDoc, evidence };
        fs.writeFileSync(path.join(outDir, fragDir, `${id}.json`), JSON.stringify(frag, null, 2) + '\n');
        fragments.push(frag);
        return frag;
      },
    };
  }

  return {
    flow,
    async close() {
      if (browser) await browser.close();
      fs.writeFileSync(idFile, String(nextId));
      fs.rmSync(path.join(outDir, 'video/.tmp'), { recursive: true, force: true });
      return fragments;
    },
  };
}
