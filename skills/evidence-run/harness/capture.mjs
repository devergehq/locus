// capture.mjs — record flows as evidence-run/v1 fragments.
//
// Copy this file into a scratch directory OUTSIDE the repository under test, install
// Playwright there (`npm i playwright`), and import it from your own driver script. A copy
// taken from a read-only install keeps its mode: `chmod u+w capture.mjs` before you edit it.
//
//   import { openRun } from './capture.mjs';
//   const run = await openRun({ outDir: EV_DIR, baseURL: 'https://app.test', run: 1,
//                               contextOptions: { ignoreHTTPSErrors: true } });
//   const f = await run.flow({ id: 'f1-apply-code', title: 'Apply a code', actor: 'Shopper',
//                              touches: ['app/Discounts/**'] });
//   await f.page.goto('/cart');
//   await f.step('Cart before a code', { observed: 'Total $120.00', waitFor: 'text=Total' });
//   await f.closeup('The total line', '.cart-total', { observed: '$120.00' });
//   ...
//   await f.finish();
//   await run.close();       // writes EV_DIR/runs/<n>/fragments/<flow>.json
//
// Then `python3 render.py assemble EV_DIR` folds the fragments into EV_DIR/evidence.json
// (run 1) or EV_DIR/runs/<n>/rerun.json (a surgical run, for `rerun.py merge`).
//
// What it records, per flow: one browser context with video on; a screenshot per step, and a
// close-up wherever you ask for one; every non-GET request and every response of 400 or more
// since the previous step, as an `http` evidence item tied to that step. API-only flows use
// `f.http(...)` and need no browser.
//
// Credentials never reach disk:
//   - Sign-in traffic is not captured at all by default: any request to a login, logout,
//     OAuth, callback, token or session path, any request whose body carries a password, and
//     any host in `excludeHosts`. A sign-in on another host (an identity provider) excludes
//     that whole host for the rest of the run: its console logs and pings can carry anything.
//     Pass your own `exclude(req)` to change that.
//   - Dev-tool traffic is not evidence and is skipped: Next's dev overlay, HMR, Vite, Laravel
//     Boost's browser logs. `ignore(req)` replaces that list.
//   - run.close() adds to runs/N/capture.json: how many requests were excluded as sign-in and
//     on which hosts, which hosts were excluded whole after serving a sign-in, and how many
//     were skipped as dev tools. Every openRun of the run adds to it, so a retry pass does not
//     lose the first pass's counts. `render.py assemble` puts it on the page.
//
// Never call `f.page.close()` yourself: `finish()` closes the flow's context. Closing the
// page first can leave Playwright's video encoder running, and the driver never exits (seen
// on Playwright 1.57; a real renderer crash does not do this).
//
// A flow that fails: call `await f.fail('why')` before `finish()`. It records a note saying
// the flow stopped and why, so the attempt is visible on the page. To drive it again in the
// same run, pass `retry: true` to run.flow() with the same id: the attempt's files are
// numbered (`f1-table-a2.webm`), and both attempts stay in the evidence.
//   - What is captured is redacted at capture: credential headers, secret-named fields in a
//     JSON or form body, secrets in a URL's query, an OAuth code beside its state, bearer
//     tokens and JWTs in text. render.py and evidence_lint.py check again and refuse.
//
// Signing in: it never types a credential for you. Sign in the way `run.env.auth` will say
// you did. To sign in once and reuse it, keep the state in memory, never in a file:
//
//   const login = await run.flow({ id: 'f0-sign-in', ... });   // sign in, step, then:
//   const state = await login.storageState();                  // cookies, in memory only
//   await login.finish();
//   const f2 = await run.flow({ id: 'f2-search', storageState: state, ... });
//
// Each flow may set its own `viewport` (a phone-width flow beside desktop ones), `storageState`
// and `contextOptions`; they override the run's.
//
// `observed` may be a function, `async (page) => string`, called after `waitFor` holds, so a
// value read from the page is read once the page shows it. A plain string is written by you.
// `stub` may be one id or a list ('S1' or ['S1', 'S2']) when an item shows more than one.

import fs from 'node:fs';
import path from 'node:path';

const REDACTED = '[REDACTED]';
const SECRET_HEADERS = new Set([
  'authorization', 'proxy-authorization', 'cookie', 'set-cookie',
  'x-api-key', 'x-auth-token', 'x-csrf-token', 'x-xsrf-token',
]);
const KEEP_HEADERS = new Set(['content-type', 'accept', 'location', 'retry-after', 'x-request-id']);
const MAX_BODY = 20_000;

// Mirrors evidence_common.SECRET_KEY. The two must agree; scripts/test-evidence-run.sh checks it.
export const SECRET_KEY = new RegExp(
  '^(.*_)?(password|passwd|pwd|secret|api_?key|access_?token|refresh_?token|id_?token|'
  + 'auth_?token|session_?id|bearer|private_?key|client_?secret|code_?verifier|'
  + 'token|csrf_?token|xsrf_?token|otp|one_?time_?(code|password)|totp|mfa_?code|recovery_?code)'
  + '(_(confirmation|confirm|again|repeat|new|old|current|plain|value))?$', 'i');
const SECRET_TEXT = [
  /\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*/gi,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g,
  /\bBasic\s+[A-Za-z0-9+/]{12,}=*/g,
];
const FORM_PAIR = /(^|[?&;\s])([A-Za-z0-9_.\-[\]]+)=([^&\s#"']*)/g;
const SIGN_IN_PATH = /(^|\/)(login|logout|signin|sign-in|sign_in|signout|sign-out|oauth|oauth2|authorize|callback|token|session|sessions|auth|sso|saml|mfa|2fa|two-factor)(\/|$)/i;

const DEV_TOOL_PATH = /^\/(__nextjs[^/]*|_next\/webpack-hmr|_next\/static\/webpack|@vite|@react-refresh|@id\/|@fs\/|__vite_ping|_boost|_debugbar|_ignition|telescope\/telescope-api|__webpack_hmr|sockjs-node)/i;

// Requests that are the dev server talking to itself, never the app's behaviour.
export function isDevToolTraffic(url) {
  try { return DEV_TOOL_PATH.test(new URL(url).pathname); } catch { return false; }
}

const formKey = (k) => k.replace(/\]$/, '').split(/[[\].]/).pop() || k;

// Redact every credential in a string: JSON held as text, form pairs, a URL's query, tokens.
// A stack trace or an error page names the machine's home directory, and so the person's
// username. It is no secret, but it is personal and nothing in a review needs it: `~/` keeps
// the path readable. Mirrors evidence_common.HOME_PATH.
export const HOME_PATH = /(?:\/Users|\/home)\/[^/\s"'\\]+(?=\/)|[A-Za-z]:\\{1,2}Users\\{1,2}[^\\\s"']+(?=\\)/g;
export const stripHome = (text) => (typeof text === 'string' ? text.replace(HOME_PATH, '~') : text);

export function redactText(text) {
  return stripHome(redactSecretsInText(text));
}

function redactSecretsInText(text) {
  if (typeof text !== 'string' || text === '') return text;
  const t = text.trim();
  if ((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))) {
    try { return JSON.stringify(redactValue(JSON.parse(t))); } catch { /* not JSON after all */ }
  }
  const oauth = /(^|[?&])state=/i.test(text);
  let out = text.replace(FORM_PAIR, (m, lead, key, value) => {
    if (!value || value.startsWith(REDACTED) || value.startsWith('%5BREDACTED')) return m;
    const name = formKey(key);
    return SECRET_KEY.test(name) || (oauth && name.toLowerCase() === 'code') ? `${lead}${key}=${REDACTED}` : m;
  });
  for (const rx of SECRET_TEXT) out = out.replace(rx, REDACTED);
  return out;
}

// Redact a parsed body: secret-named fields whole, strings inside by redactText.
export function redactValue(v) {
  if (Array.isArray(v)) return v.map(redactValue);
  if (v && typeof v === 'object') {
    const out = {};
    for (const [k, val] of Object.entries(v)) {
      out[k] = typeof val === 'string' && val !== '' && SECRET_KEY.test(k) ? REDACTED : redactValue(val);
    }
    return out;
  }
  return typeof v === 'string' ? redactText(v) : v;
}

export function headersFor(h) {
  const out = {};
  for (const [k, v] of Object.entries(h || {})) {
    const key = k.toLowerCase();
    if (SECRET_HEADERS.has(key)) out[key] = REDACTED;
    else if (KEEP_HEADERS.has(key)) out[key] = key === 'location' ? redactText(v) : v;
  }
  return out;
}

export function bodyFor(text) {
  if (text == null || text === '') return undefined;
  if (typeof text !== 'string') return redactValue(text);
  let cut = '';
  if (text.length > MAX_BODY) { cut = `… [${text.length - MAX_BODY} more characters]`; text = text.slice(0, MAX_BODY); }
  try { return redactValue(JSON.parse(text)); } catch { return redactText(text) + cut; }
}

// The default: sign-in traffic is never captured. `url` and `postData` are plain strings so a
// test can call it without a browser.
export function isSignInTraffic(url, postData, excludeHosts = []) {
  let u;
  try { u = new URL(url); } catch { return false; }
  if (excludeHosts.some((h) => u.hostname === h || u.hostname.endsWith('.' + h) || (h.startsWith('*.') && u.hostname.endsWith(h.slice(1))))) return true;
  if (SIGN_IN_PATH.test(u.pathname)) return true;
  if (postData && /(^|[&{",\s])"?(password|passwd|pwd)"?\s*[=:]/i.test(postData)) return true;
  return false;
}

const pad = (n) => String(n).padStart(2, '0');

async function waitForState(page, waitFor) {
  if (!waitFor || !page) return;
  if (typeof waitFor === 'function') return waitFor(page);
  const loc = typeof waitFor === 'string' ? page.locator(waitFor).first() : waitFor;
  await loc.waitFor({ state: 'visible' });
}

// What a full-page screenshot actually reaches. When the document does not scroll but a
// container inside it does, Playwright's fullPage stops at the window: say so.
async function shotScope(page, fullPage) {
  if (!fullPage) return 'viewport';
  const innerScroll = await page.evaluate(() => {
    const doc = document.scrollingElement || document.documentElement;
    if (doc.scrollHeight > window.innerHeight + 1) return false;
    for (const el of document.querySelectorAll('body *')) {
      const s = getComputedStyle(el);
      if (/(auto|scroll)/.test(s.overflowY) && el.clientHeight > 150 && el.scrollHeight > el.clientHeight + 1) return true;
    }
    return false;
  }).catch(() => false);
  return innerScroll ? 'viewport' : 'full_page';
}

// Let a scrolling container grow to its content for one shot, then put it back.
async function withExpanded(page, selector, fn) {
  if (!selector) return fn();
  await page.evaluate((sel) => {
    window.__evExpanded = [];
    let el = document.querySelector(sel);
    while (el && el !== document.body) {
      window.__evExpanded.push([el, el.getAttribute('style')]);
      el.style.setProperty('height', 'auto', 'important');
      el.style.setProperty('max-height', 'none', 'important');
      el.style.setProperty('overflow', 'visible', 'important');
      el = el.parentElement;
    }
  }, selector);
  try { return await fn(); } finally {
    await page.evaluate(() => {
      for (const [el, style] of window.__evExpanded || []) style == null ? el.removeAttribute('style') : el.setAttribute('style', style);
      delete window.__evExpanded;
    }).catch(() => {});
  }
}

// Thrown when a UI flow cannot get a browser. `noDriver: true` lets a driver catch it and move
// the flow's rows to plan.not_run with `why` = the message, instead of trying again.
export class NoDriver extends Error {
  constructor(what, cause) {
    super(`No browser to drive: ${what}. Ask the human once whether to install one into the `
      + 'scratch directory (npm i playwright && npx playwright install chromium); never globally, never in '
      + 'the repository. If they decline, or it fails, do not retry: list this flow\'s rows under '
      + `plan.not_run with this reason, and run the API, CLI and data flows. (${cause?.message?.split('\n')[0] ?? ''})`);
    this.name = 'NoDriver';
    this.noDriver = true;
  }
}

export async function openRun({
  outDir,
  baseURL,
  viewport = { width: 1440, height: 900 },
  run = 1,
  startId,
  headless = true,
  video = true,
  storageState,
  launchOptions = {},
  contextOptions = {},
  excludeHosts = [],
  exclude,
  ignore = (req) => isDevToolTraffic(req.url()),
  logNetwork = (req, res) => req.method() !== 'GET' || (res && res.status() >= 400),
} = {}) {
  // Hosts a sign-in was seen on, other than the app's own. Everything they serve is excluded
  // from then on: an identity provider's logs and pings are not the change's evidence.
  const appHost = (() => { try { return new URL(baseURL).hostname; } catch { return ''; } })();
  const learned = new Set();
  // Two different things are left out, and the page says which: sign-in requests (a login, a
  // callback) and everything else from a host after it served a sign-in. An asset whose path
  // merely says "auth" (a Vite module) is neither: it is excluded but not counted.
  const counts = { excluded_sign_in: 0, excluded_hosts: new Set(), learned_host_requests: 0, ignored_dev_tools: 0 };
  // Only a page load or a form/API post is a sign-in worth learning a host from. A script or a
  // module whose path happens to say "auth" (Pages/Auth/Login.vue) is not.
  const isCall = (req) => {
    const type = typeof req.resourceType === 'function' ? req.resourceType() : 'document';
    return ['document', 'xhr', 'fetch', 'other'].includes(type) || req.method() === 'POST';
  };
  const canLearn = (req) => isCall(req)
    && ((typeof req.isNavigationRequest === 'function' && req.isNavigationRequest()) || req.method() === 'POST');
  const isExcluded = (req) => {
    const url = req.url();
    let host = '';
    try { host = new URL(url).hostname; } catch { /* not a URL */ }
    const hit = exclude ? exclude(req) : isSignInTraffic(url, req.postData(), excludeHosts);
    if (!hit) {
      if (!exclude && learned.has(host)) { counts.learned_host_requests += 1; return true; }
      return false;
    }
    if (host && host !== appHost && !exclude && canLearn(req)) learned.add(host);
    if (isCall(req)) { counts.excluded_sign_in += 1; if (host) counts.excluded_hosts.add(host); }
    return true;
  };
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
  // No browser is not a bug to work around. Say plainly what is missing and what to do, once,
  // so the run records it instead of retrying: API, CLI and data flows still run without one.
  const ensureBrowser = async () => {
    if (!browser) {
      let chromium;
      try {
        ({ chromium } = await import('playwright'));
      } catch (e) {
        throw new NoDriver('the playwright package is not installed in the scratch directory', e);
      }
      try {
        browser = await chromium.launch({ headless, ...launchOptions });
      } catch (e) {
        throw new NoDriver('Playwright could not start a browser (none installed, or blocked)', e);
      }
    }
    return browser;
  };

  const fragments = [];
  const fragPath = (fid, attempt) => path.join(outDir, fragDir, attempt > 1 ? `${fid}.a${attempt}.json` : `${fid}.json`);
  const attemptsSoFar = (fid) => {
    let n = 0;
    while (fs.existsSync(fragPath(fid, n + 1))) n += 1;
    return n;
  };

  async function flow({
    id, title, actor, mode = 'ui', touches = [], stubs = [], label, note,
    viewport: flowViewport, storageState: flowState, contextOptions: flowContext = {}, retry = false,
  }) {
    if (!/^[a-z0-9][a-z0-9-]*$/.test(id)) throw new Error(`flow id ${id} must be kebab-case`);
    // A flow driven twice in one run keeps its id (the plan names it) but not its files.
    const before = attemptsSoFar(id);
    if (before && !retry) throw new Error(`flow ${id} was already driven in run ${run}: pass retry: true to drive it again`);
    const attempt = before + 1;
    const fileId = attempt > 1 ? `${id}-a${attempt}` : id;
    const evidence = [];
    const flowDoc = { id, title, mode, run, touches, ...(label && { label }), ...(actor && { actor }), ...(stubs.length && { stubs }), ...(note && { note }) };
    let stepNo = 0;
    let closeups = 0;
    let pending = [];
    // A response's body is read asynchronously, so a capture can still be in flight when the
    // next step fires. Each step waits for them, or a call lands on the step after its own.
    let inflight = [];
    let context, page;
    const vp = flowViewport || viewport;

    if (mode === 'ui') {
      const b = await ensureBrowser();
      context = await b.newContext({
        baseURL, viewport: vp, storageState: flowState ?? storageState,
        ...contextOptions, ...flowContext,
        ...(video && { recordVideo: { dir: path.join(outDir, 'video/.tmp'), size: vp } }),
      });
      page = await context.newPage();
      const capture = async (res) => {
        const req = res.request();
        if (isExcluded(req)) return;
        if (ignore(req)) { counts.ignored_dev_tools += 1; return; }
        if (!logNetwork(req, res)) return;
        let resBody;
        try { resBody = bodyFor(await res.text()); } catch { /* body gone after navigation */ }
        pending.push({
          method: req.method(), url: redactText(req.url()), status: res.status(),
          request: { headers: headersFor(await req.allHeaders().catch(() => ({}))), body: bodyFor(req.postData()) },
          response: { headers: headersFor(await res.allHeaders().catch(() => ({}))), body: resBody },
        });
      };
      page.on('response', (res) => { inflight.push(capture(res)); });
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

    const locate = (target) => (typeof target === 'string' ? page.locator(target).first() : target);
    const targetLabel = (target, label) => label || (typeof target === 'string' ? target : String(target));
    const observe = async (observed) => (typeof observed === 'function' ? observed(page) : observed);

    return {
      id,
      page,
      context,

      // The signed-in state, in memory, for the next flow's `storageState`. Never write it to
      // a file: it holds the session cookies.
      async storageState() {
        if (!context) throw new Error(`flow ${id} has no browser context`);
        return context.storageState();
      },

      // Screenshot the page as it is now, and attach the calls made since the last step.
      //   waitFor  - a selector, locator or async (page) => {} that must hold before anything
      //              is read or captured. Describe in `observed` only what you waited for.
      //   target   - screenshot this element instead of the page (a close-up as the step).
      //   expand   - a scrolling container to grow to its content for a full-page shot.
      //   label    - how to name `target` on the page when it is a locator, not a selector.
      async step(caption, { observed, stub, fullPage = true, waitFor, target, expand, label } = {}) {
        if (page) {
          await page.waitForLoadState('networkidle').catch(() => {});
          await waitForState(page, waitFor);   // before the step is numbered: a failed wait burns nothing
        }
        stepNo += 1;
        observed = await observe(observed);
        await settle();
        flushHttp(stepNo, Boolean(stub), stub);
        if (page) {
          const file = `shots/${prefix}${fileId}-${pad(stepNo)}.png`;
          let shot;
          if (target) {
            await locate(target).screenshot({ path: path.join(outDir, file) });
            shot = 'element';
          } else {
            shot = await withExpanded(page, expand, async () => {
              await page.screenshot({ path: path.join(outDir, file), fullPage });
              return expand ? 'full_page' : shotScope(page, fullPage);
            });
          }
          evidence.push({
            id: newId(), kind: 'screenshot', flow: id, step: stepNo, run, caption, file, shot,
            ...(target && { target: targetLabel(target, label) }),
            ...(observed && { observed }), ...(stub && { stubbed: true, stub }),
          });
        } else {
          evidence.push({ id: newId(), kind: 'note', flow: id, step: stepNo, run, caption, ...(observed && { observed }) });
        }
        return evidence[evidence.length - 1].id;
      },

      // A close-up of one element, as its own screenshot on the current step: a row, a menu,
      // a toast. Takes the same `waitFor`.
      async closeup(caption, target, { observed, stub, waitFor, label } = {}) {
        if (!page) throw new Error(`flow ${id} has no page to take a close-up of`);
        await waitForState(page, waitFor);
        observed = await observe(observed);
        closeups += 1;
        const step = Math.max(stepNo, 1);
        const file = `shots/${prefix}${fileId}-${pad(step)}-c${closeups}.png`;
        await locate(target).screenshot({ path: path.join(outDir, file) });
        const item = {
          id: newId(), kind: 'screenshot', flow: id, step, run, caption, file, shot: 'element',
          target: targetLabel(target, label),
          ...(observed && { observed }), ...(stub && { stubbed: true, stub }),
        };
        evidence.push(item);
        return item.id;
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
            method, url: redactText(full), status: res.status, duration_ms: Date.now() - started,
            request: { headers: headersFor({ 'content-type': 'application/json', ...headers }), body: bodyFor(body) },
            response: { headers: headersFor(Object.fromEntries(res.headers)), body: bodyFor(text) },
          },
          ...(stub && { stubbed: true, stub }),
        };
        evidence.push(item);
        return { status: res.status, body: bodyFor(text), id: item.id };
      },

      // The flow stopped before it was done: record why, as a note on the step it reached, and
      // a screenshot of where it stopped when there is a page. Then call finish().
      async fail(reason) {
        let shotOk = false;
        await settle();
        flushHttp(Math.max(stepNo, 1));
        if (page) {
          const file = `shots/${prefix}${fileId}-stopped.png`;
          shotOk = await page.screenshot({ path: path.join(outDir, file) }).then(() => true, () => false);
          if (shotOk) evidence.push({ id: newId(), kind: 'screenshot', flow: id, step: Math.max(stepNo, 1), run, caption: 'Where the flow stopped', file, shot: 'viewport', observed: reason });
        }
        // Say when there is no picture, so a missing screenshot is never mistaken for a lost one.
        const why = page && !shotOk ? `${reason} (no screenshot: the page had crashed or closed; drive it again in a new context)` : reason;
        evidence.push({ id: newId(), kind: 'note', flow: id, step: Math.max(stepNo, 1), run, caption: `Flow stopped${attempt > 1 ? ` (attempt ${attempt})` : ''}`, observed: why });
        return evidence[evidence.length - 1].id;
      },

      // Anything else worth keeping: a DB read, log lines, a CLI run. `kind` is db, log or cli
      // and `block` is that kind's block as the contract defines it. Redacted like a body.
      record(kind, caption, block, { observed, step, stub } = {}) {
        const item = {
          id: newId(), kind, flow: id, step: step ?? Math.max(stepNo, 1), run, caption,
          ...(observed && { observed }), [kind]: redactValue(block), ...(stub && { stubbed: true, stub }),
        };
        evidence.push(item);
        return item.id;
      },

      async finish() {
        await settle();
        flushHttp(Math.max(stepNo, 1));
        if (context) {
          // A crashed or closed page must not cost the flow its evidence: save what there is.
          const video = page.video();
          await context.close().catch(() => {});
          const file = `video/${prefix}${fileId}.webm`;
          const saved = video && await video.saveAs(path.join(outDir, file)).then(() => true, () => false);
          if (saved) {
            await video.delete().catch(() => {});
            const vid = newId();
            evidence.push({
              id: vid, kind: 'video', flow: id, run, file,
              caption: `Recording of ${title}${attempt > 1 ? ` (attempt ${attempt})` : ''}`,
              // A recording of a stubbed flow shows the stub, so it carries the flow's stubs.
              ...(stubs.length && { stubbed: true, stub: stubs.length === 1 ? stubs[0] : stubs }),
            });
            flowDoc.video = vid;
          }
        }
        // A retry's items say which attempt they belong to, so a reader never has to infer it.
        if (attempt > 1) for (const e of evidence) e.attempt = attempt;
        const frag = { flow: flowDoc, evidence };
        fs.writeFileSync(fragPath(id, attempt), JSON.stringify(frag, null, 2) + '\n');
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
      // Add to what earlier passes of this run recorded, never replace it.
      const capFile = path.join(outDir, 'runs', String(run), 'capture.json');
      const prev = fs.existsSync(capFile) ? JSON.parse(fs.readFileSync(capFile, 'utf8')) : {};
      const union = (a, b) => [...new Set([...(a || []), ...b])].sort();
      const capture = {
        excluded_sign_in: (prev.excluded_sign_in || 0) + counts.excluded_sign_in,
        excluded_hosts: union(prev.excluded_hosts, counts.excluded_hosts),
        learned_hosts: union(prev.learned_hosts, learned),
        learned_host_requests: (prev.learned_host_requests || 0) + counts.learned_host_requests,
        ignored_dev_tools: (prev.ignored_dev_tools || 0) + counts.ignored_dev_tools,
        passes: (prev.passes || 0) + 1,
      };
      fs.writeFileSync(capFile, JSON.stringify(capture, null, 2) + '\n');
      fragments.capture = capture;
      fs.rmSync(path.join(outDir, 'video/.tmp'), { recursive: true, force: true });
      return fragments;
    },
  };
}
