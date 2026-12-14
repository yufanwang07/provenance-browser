// Provenance Browser Bridge: connects to the local Provenance Browser daemon (ws://127.0.0.1:<port>/ext), proves
// both sides know the pairing token (HMAC challenge both ways, the token itself never crosses the socket), then runs
// the daemon's commands in the tabs of its own tab group. First-time pairing needs no copy-paste: while the setup
// command is waiting (a one-time, 10-minute window), the daemon offers the token; the extension takes it only after
// the human clicks Approve on its page, which shows the same code as the terminal. Only tabs in that group are
// touched; chrome://, extension pages and the Web Store are refused; the badge and an in-page glow show while the
// agent is driving; cancelling Chrome's "started debugging" bar or pressing Stop in the popup pauses the agent until
// resumed. The group's title comes from the daemon on connect (kept in storage), so an existing group stays the
// agent's across updates.
const DEFAULT_PORT = 18765;
const DEFAULT_GROUP = 'Provenance';
const BRAND = 'Provenance Browser Bridge';
let GROUP_TITLE = DEFAULT_GROUP;
let setupCmd = 'provenance-browser setup chrome';
chrome.storage.local.get(['group', 'setupCmd']).then(c => {
  if (c.group) GROUP_TITLE = c.group;
  if (c.setupCmd) setupCmd = c.setupCmd;
}).catch(() => {});
const VERSION = chrome.runtime.getManifest().version;
const CDP_ALLOWED = new Set(['Runtime.evaluate', 'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent', 'Input.insertText',
  'Page.captureScreenshot', 'Page.getLayoutMetrics', 'DOM.setFileInputFiles', 'DOM.getBoxModel', 'DOM.describeNode',
  'Accessibility.getFullAXTree', 'Accessibility.getPartialAXTree', 'Emulation.setFocusEmulationEnabled']);
const LOG_CAP = 300;

let ws = null, authed = false, state = 'starting', detail = '', retry = 1000, timer = null, lastCmd = 0;
let pairing = null;              // {sock, code} while a pairing offer waits for the human's Approve
const shownCodes = new Set();    // offers whose approval page was already opened
const attached = new Set();
const logs = new Map();          // tabId -> {console: [], net: Map(requestId -> entry)}
const events = {newTabs: [], downloads: [], openers: {}, dialogs: []};
// native dialogs (alert/confirm/prompt/beforeunload) in agent tabs, seen through the debugger: an alert is accepted
// and reported; a confirm/prompt/beforeunload gets the command's planned answer (--dialog), else it waits for the
// daemon's `dialog` op (the page is frozen meanwhile, so ops in flight on that tab stop with 'dialog open') and is
// dismissed after dialogTimeout. Every outcome goes back to the daemon as an event.
const dialogs = new Map();       // tabId -> the dialog waiting there {type, message, default, since, timer}
const dialogWaiters = new Map(); // tabId -> Set of reject fns of ops in flight on that tab
let dialogPlan = null;           // {accept, text, until}
let dialogTimeout = 120000;
const PAGE_OPS = new Set(['frames', 'cdp', 'mouse', 'settle', 'nav']);
const ACTING = new Set(['click', 'fill', 'select', 'dragHtml5']);  // page.js calls that may open a dialog
const glowAt = new Map();        // tabId -> last time the glow was (re)shown
const frameWaiters = new Map();  // tabId -> resolver for first Page.screencastFrame
let idleTimer = null;

// ------------------------------------------------------------------ utils
const sleep = ms => new Promise(r => setTimeout(r, ms));
const hex = buf => [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('');
const rand = () => hex(crypto.getRandomValues(new Uint8Array(16)));
async function hmac(token, msg) {
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(token), {name: 'HMAC', hash: 'SHA-256'},
                                            false, ['sign']);
  return hex(await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(msg)));
}
function safeEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) return false;
  let d = 0;
  for (let i = 0; i < a.length; i++) d |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return d === 0;
}
async function cfg() {
  const c = await chrome.storage.local.get(['token', 'port', 'paused']);
  return {token: (c.token || '').trim(), port: +c.port || DEFAULT_PORT, paused: !!c.paused};
}
function allowedUrl(url) {
  if (!url || url === 'about:blank') return true;
  let u;
  try { u = new URL(url); } catch (e) { return false; }
  if (!['http:', 'https:'].includes(u.protocol)) return false;
  if (u.hostname === 'chromewebstore.google.com') return false;
  if (u.hostname === 'chrome.google.com' && u.pathname.startsWith('/webstore')) return false;
  return true;
}
function refuse(url) {
  throw new Error(`refused: ${String(url).slice(0, 80)} (only http(s) pages; chrome://, extension pages, files and the `
                  + 'Web Store are off limits)');
}

// ------------------------------------------------------------------ badge / indicator
function setState(s, d = '') {
  state = s; detail = d;
  const map = {driving: ['ON', '#ff8a1f'], ready: ['', '#2e7d32'], denied: ['!', '#c62828'], paused: ['II', '#757575'],
               unpaired: ['', '#757575'], pairing: ['?', '#ff8a1f']};
  const [text, color] = map[s] || ['', '#757575'];
  chrome.action.setBadgeText({text}).catch(() => {});
  chrome.action.setBadgeBackgroundColor({color}).catch(() => {});
  chrome.action.setTitle({title: `${BRAND}: ${s}${d ? ' (' + d + ')' : ''}`}).catch(() => {});
}
async function glow(tabId) {
  lastCmd = Date.now();
  if (state === 'ready') setState('driving');
  const t = glowAt.get(tabId) || 0;
  if (Date.now() - t > 2500) {
    glowAt.set(tabId, Date.now());
    try { await call(tabId, 'indicator', {}, [0]); } catch (e) {}
  }
  clearTimeout(idleTimer);
  idleTimer = setTimeout(stopGlow, 6000);
}
async function stopGlow() {
  if (state === 'driving') setState('ready');
  const ids = [...glowAt.keys()];
  glowAt.clear();
  for (const id of ids) { try { await call(id, 'indicator', {off: true}, [0]); } catch (e) {} }
}

// ------------------------------------------------------------------ tabs in our group
async function ourGroups() { return chrome.tabGroups.query({title: GROUP_TITLE}); }
async function ourTabs() {
  const out = [];
  for (const g of await ourGroups()) out.push(...await chrome.tabs.query({groupId: g.id}));
  return out;
}
async function ourTab(tabId) {
  let tab;
  try { tab = await chrome.tabs.get(tabId); } catch (e) { throw new Error(`no tab ${tabId}`); }
  const groups = await ourGroups();
  if (!groups.some(g => g.id === tab.groupId)) throw new Error(`tab ${tabId} isn't in the ${GROUP_TITLE} group`);
  return tab;
}
async function usableTab(tabId) {
  const tab = await ourTab(tabId);
  const url = tab.pendingUrl || tab.url;
  if (!allowedUrl(url)) refuse(url);
  return tab;
}
async function addToGroup(tab) {
  const groups = (await ourGroups()).filter(g => g.windowId === tab.windowId);
  if (groups.length) { await chrome.tabs.group({tabIds: [tab.id], groupId: groups[0].id}); return; }
  const gid = await chrome.tabs.group({tabIds: [tab.id], createProperties: {windowId: tab.windowId}});
  await chrome.tabGroups.update(gid, {title: GROUP_TITLE, color: 'orange'});
}
function info(t) { return {id: t.id, title: t.title || '', url: t.pendingUrl || t.url || '', active: t.active,
                           status: t.status, opener: t.openerTabId ?? null}; }
async function waitLoad(tabId, timeout = 15000, url = null) {
  // url: the page being opened; a new tab sits on about:blank until that navigation commits, which in a busy Chrome
  // (several tabs opened at once) can take longer than the grace period, so it doesn't count as loaded before then
  // (at most 5 s: a download link leaves the tab blank for good)
  const start = Date.now(), end = start + timeout;
  await sleep(150);
  let sawLoading = false;
  while (Date.now() < end) {
    let t;
    try { t = await chrome.tabs.get(tabId); } catch (e) { return null; }
    const blank = url && url !== 'about:blank' && (!t.url || t.url === 'about:blank') && Date.now() < start + 5000;
    if (t.status === 'loading') sawLoading = true;
    else if (t.status === 'complete' && !blank && (sawLoading || Date.now() > start + 600)) return t;
    await sleep(100);
  }
  return chrome.tabs.get(tabId).catch(() => null);
}
async function settle(tabId, ms = 8000) {  // after an action: give a navigation a moment to start, then finish
  await sleep(250);
  const end = Date.now() + ms;
  while (Date.now() < end) {
    let t;
    try { t = await chrome.tabs.get(tabId); } catch (e) { return null; }
    if (t.status !== 'loading') return t;
    await sleep(100);
  }
  return chrome.tabs.get(tabId).catch(() => null);
}

chrome.tabs.onCreated.addListener(async tab => {
  // a tab opened from an agent tab (target=_blank, window.open) is the agent's too; Chrome usually puts it in the
  // group by itself, otherwise it's added
  try {
    const groups = await ourGroups();
    const ours = id => groups.some(g => g.id === id);
    if (ours(tab.groupId)) {
      events.newTabs.push(tab.id);
      if (tab.openerTabId != null) events.openers[tab.id] = tab.openerTabId;
      return;
    }
    if (tab.openerTabId == null) return;
    const opener = await chrome.tabs.get(tab.openerTabId);
    if (!ours(opener.groupId)) return;
    events.newTabs.push(tab.id);
    events.openers[tab.id] = tab.openerTabId;  // the daemon gives the popup to the session that owns the opener
    await chrome.tabs.group({tabIds: [tab.id], groupId: opener.groupId});
  } catch (e) {}
});
chrome.tabs.onRemoved.addListener(id => { attached.delete(id); logs.delete(id); glowAt.delete(id); frameWaiters.delete(id); });
chrome.downloads.onChanged.addListener(async d => {
  if (!d.state || d.state.current !== 'complete') return;
  const [it] = await chrome.downloads.search({id: d.id});
  if (it && Date.now() - lastCmd < 120000) events.downloads.push({id: it.id, filename: it.filename, bytes: it.fileSize,
                                                                  url: it.finalUrl || it.url});
});

// ------------------------------------------------------------------ page scripts + debugger
async function call(tabId, fn, arg, frameIds) {
  // injectImmediately: don't wait for every frame (an ad that never finishes loading) to reach document_idle
  const target = frameIds ? {tabId, frameIds} : {tabId, allFrames: true};
  await chrome.scripting.executeScript({target, files: ['page.js'], injectImmediately: true});
  const res = await chrome.scripting.executeScript({target, func: (n, a) => globalThis.__bpy[n](a), args: [fn, arg ?? null],
                                                   injectImmediately: true});
  return res.map(r => ({frameId: r.frameId, result: r.result === undefined ? null : r.result}));
}
async function attach(tabId) {
  if (attached.has(tabId)) return;
  await chrome.debugger.attach({tabId}, '1.3');
  attached.add(tabId);
  for (const m of ['Runtime.enable', 'Log.enable', 'Network.enable', 'Page.enable']) {
    try { await chrome.debugger.sendCommand({tabId}, m, {}); } catch (e) {}
  }
}
function bucket(tabId) {
  if (!logs.has(tabId)) logs.set(tabId, {console: [], net: new Map()});
  return logs.get(tabId);
}
const argText = a => a.value !== undefined ? (typeof a.value === 'string' ? a.value : JSON.stringify(a.value))
                                            : (a.description || a.type);
const pubDialog = d => ({type: d.type, message: d.message, default: d.default});
function dialogNote(tabId, d, how, text) { events.dialogs.push({tabId, ...pubDialog(d), how, text: text ?? null}); }
function answerDialog(tabId, accept, text) {
  const p = {accept: !!accept};
  if (accept && text != null) p.promptText = String(text);
  return chrome.debugger.sendCommand({tabId}, 'Page.handleJavaScriptDialog', p);
}
function onDialog(tabId, p) {
  const d = {type: p.type, message: String(p.message || '').slice(0, 2000), default: p.defaultPrompt || ''};
  const plan = dialogPlan && dialogPlan.until > Date.now() ? dialogPlan : null;
  if (d.type === 'alert' || plan) {
    const accept = d.type === 'alert' || plan.accept;
    const text = accept && d.type === 'prompt' ? (plan && plan.text != null ? plan.text : d.default) : null;
    answerDialog(tabId, accept, text).catch(() => {});
    dialogNote(tabId, d, accept ? 'accepted' : 'dismissed', text);
    return;
  }
  d.since = Date.now();
  d.timer = setTimeout(() => {
    if (dialogs.get(tabId) !== d) return;
    dialogs.delete(tabId);
    answerDialog(tabId, false).catch(() => {});
    dialogNote(tabId, d, 'timeout');
  }, dialogTimeout);
  dialogs.set(tabId, d);
  dialogNote(tabId, d, 'waiting');
  for (const rej of dialogWaiters.get(tabId) || []) rej(new Error('dialog open: ' + JSON.stringify(pubDialog(d))));
}
function noDialog(tabId) {
  const d = dialogs.get(tabId);
  if (d) throw new Error('dialog open: ' + JSON.stringify(pubDialog(d)));
}
chrome.debugger.onEvent.addListener((src, method, p) => {
  if (method === 'Page.javascriptDialogOpening') { onDialog(src.tabId, p); return; }
  if (method === 'Page.javascriptDialogClosed') {  // answered by the human (or gone with its page), not by us
    const d = dialogs.get(src.tabId);
    if (d) { dialogs.delete(src.tabId); clearTimeout(d.timer); dialogNote(src.tabId, d, p.result ? 'accepted' : 'dismissed', p.result && d.type === 'prompt' ? p.userInput : null); }
    return;
  }
  if (method === 'Page.screencastFrame') {
    chrome.debugger.sendCommand({tabId: src.tabId}, 'Page.screencastFrameAck', {sessionId: p.sessionId}).catch(() => {});
    const wake = frameWaiters.get(src.tabId);
    if (wake) { frameWaiters.delete(src.tabId); wake(); }
    return;
  }
  const b = bucket(src.tabId);
  const push = e => { b.console.push(e); if (b.console.length > LOG_CAP) b.console.shift(); };
  if (method === 'Runtime.consoleAPICalled') {
    const f = p.stackTrace && p.stackTrace.callFrames[0];
    push({t: Date.now(), level: p.type, text: (p.args || []).map(argText).join(' ').slice(0, 2000),
          at: f ? `${f.url}:${f.lineNumber + 1}` : ''});
  } else if (method === 'Runtime.exceptionThrown') {
    const d = p.exceptionDetails || {};
    push({t: Date.now(), level: 'error', text: ((d.exception && d.exception.description) || d.text || '').slice(0, 2000),
          at: d.url ? `${d.url}:${(d.lineNumber || 0) + 1}` : ''});
  } else if (method === 'Log.entryAdded') {
    push({t: Date.now(), level: p.entry.level, text: (p.entry.text || '').slice(0, 2000), at: p.entry.url || ''});
  } else if (method === 'Network.requestWillBeSent') {
    b.net.set(p.requestId, {t: Date.now(), method: p.request.method, url: p.request.url, type: p.type || ''});
    if (b.net.size > LOG_CAP) b.net.delete(b.net.keys().next().value);
  } else if (method === 'Network.responseReceived') {
    const e = b.net.get(p.requestId);
    if (e) { e.status = p.response.status; e.mime = p.response.mimeType; }
  } else if (method === 'Network.loadingFailed') {
    const e = b.net.get(p.requestId);
    if (e) e.failed = p.canceled ? 'canceled' : p.errorText;
  } else if (method === 'Network.loadingFinished') {
    const e = b.net.get(p.requestId);
    if (e) e.bytes = p.encodedDataLength;
  }
});
chrome.debugger.onDetach.addListener(async (src, reason) => {
  attached.delete(src.tabId);
  const d = dialogs.get(src.tabId);
  if (d) { dialogs.delete(src.tabId); clearTimeout(d.timer); }
  frameWaiters.delete(src.tabId);
  if (reason === 'canceled_by_user') {  // the human hit "Cancel" on Chrome's debugging bar: that's a stop
    await chrome.storage.local.set({paused: true});
    pauseNow('cancelled from the debugging bar');
  }
});

// ------------------------------------------------------------------ ops
const OPS = {
  async info() {
    const tabs = await ourTabs();
    return {version: VERSION, ua: navigator.userAgent, tabs: tabs.map(info)};
  },
  async tabs() { return (await ourTabs()).map(info); },
  async open({url, tabId, newTab, timeout}) {
    if (!allowedUrl(url)) refuse(url);
    let tab = null;
    if (!newTab && tabId != null) tab = await ourTab(tabId);
    if (tab) await chrome.tabs.update(tab.id, {url});
    else {
      const mine = await ourTabs();
      let windowId = mine.length ? mine[0].windowId : undefined;
      if (windowId === undefined) {
        const w = await chrome.windows.getLastFocused({windowTypes: ['normal']}).catch(() => null);
        windowId = w ? w.id : undefined;
      }
      if (windowId === undefined) {
        const w = await chrome.windows.create({url, focused: false});
        tab = w.tabs[0];
      } else tab = await chrome.tabs.create({url, windowId, active: false});
      await addToGroup(tab);
    }
    await glow(tab.id).catch(() => {});
    const t = await waitLoad(tab.id, timeout || 30000, url);
    return info(t || tab);
  },
  async tab({tabId}) { return info(await ourTab(tabId)); },
  async activate({tabId}) {
    const t = await ourTab(tabId);
    await chrome.tabs.update(tabId, {active: true});
    return info(t);
  },
  async close({tabId}) {
    await ourTab(tabId);
    if (attached.has(tabId)) { try { await chrome.debugger.detach({tabId}); } catch (e) {} attached.delete(tabId); }
    await chrome.tabs.remove(tabId);
    return true;
  },
  async nav({tabId, how}) {
    await usableTab(tabId);
    noDialog(tabId);
    if (how === 'back') await chrome.tabs.goBack(tabId);
    else if (how === 'forward') await chrome.tabs.goForward(tabId);
    else await chrome.tabs.reload(tabId);
    const t = await waitLoad(tabId, 20000);
    if (t && !allowedUrl(t.url)) refuse(t.url);
    return info(t);
  },
  async settle({tabId, ms}) { noDialog(tabId); const t = await settle(tabId, ms || 8000); return t ? info(t) : null; },
  async frames({tabId, fn, arg, frameIds}) {
    await usableTab(tabId);
    noDialog(tabId);
    if (ACTING.has(fn)) await attach(tabId).catch(() => {});  // so a dialog it opens is seen
    if (fn !== 'indicator') await glow(tabId);
    const frames = await chrome.webNavigation?.getAllFrames?.({tabId}).catch(() => null);
    const res = await call(tabId, fn, arg, frameIds);
    const fr = new Map((frames || []).map(f => [f.frameId, f]));
    return res.map(r => ({...r, url: (fr.get(r.frameId) || {}).url || '', parent: (fr.get(r.frameId) || {}).parentFrameId}))
      .sort((a, b) => a.frameId - b.frameId);
  },
  async cdp({tabId, method, params}) {
    if (!CDP_ALLOWED.has(method)) throw new Error(`cdp method ${method} isn't allowed`);
    await usableTab(tabId);
    noDialog(tabId);
    if (method === 'Page.captureScreenshot') {  // keep the glow out of the picture
      glowAt.delete(tabId);
      try { await call(tabId, 'indicator', {off: true}, [0]); } catch (e) {}
      lastCmd = Date.now();
    } else await glow(tabId);
    await attach(tabId);
    if (method !== 'Page.captureScreenshot') return chrome.debugger.sendCommand({tabId}, method, params || {});
    // a background or occluded tab may not paint: wake its compositor via a tiny CDP screencast without ever
    // activating the tab or focusing Chrome, then capture and stop the screencast
    const shot = () => chrome.debugger.sendCommand({tabId}, method, params || {});
    const timeout = ms => new Promise((_, rej) => setTimeout(() => rej(new Error('capture timed out')), ms));
    const wakeAndShot = async () => {
      let started = false;
      try {
        const firstFrame = new Promise(r => {
          const t = setTimeout(() => { frameWaiters.delete(tabId); r(); }, 400);
          frameWaiters.set(tabId, () => { clearTimeout(t); r(); });
        });
        try {
          await chrome.debugger.sendCommand({tabId}, 'Page.startScreencast', {
            format: 'jpeg', quality: 10, maxWidth: 32, maxHeight: 32, everyNthFrame: 1,
          });
          started = true;
        } catch (e) {
          frameWaiters.delete(tabId);
        }
        if (started) await firstFrame;
        return await Promise.race([shot(), timeout(10000)]);
      } finally {
        frameWaiters.delete(tabId);
        if (started) await chrome.debugger.sendCommand({tabId}, 'Page.stopScreencast', {}).catch(() => {});
      }
    };
    const tab = await chrome.tabs.get(tabId);
    if (!tab.active) return await wakeAndShot();
    try { return await Promise.race([shot(), timeout(3000)]); } catch (e) {
      if (e.message !== 'capture timed out') throw e;
      return await wakeAndShot();
    }
  },
  // a whole mouse sequence in one op: sent back to back (CDP keeps their order) instead of one round trip each,
  // and capped, since Chrome holds trusted mouse input for a hidden tab instead of answering
  async mouse({tabId, events: evs}) {
    await usableTab(tabId);
    noDialog(tabId);
    await glow(tabId);
    await attach(tabId);
    const cap = ms => new Promise(r => setTimeout(() => r('timeout'), ms));
    const sent = (evs || []).map(e => chrome.debugger.sendCommand({tabId}, 'Input.dispatchMouseEvent', e).then(() => 'ok'));
    const res = await Promise.race([Promise.all(sent), cap(1500 + 150 * sent.length)]);
    return {done: res !== 'timeout'};
  },
  async reload() { setTimeout(() => chrome.runtime.reload(), 100); return true; },
  async logs({tabId, kind, clear}) {
    await ourTab(tabId);
    const b = bucket(tabId);
    const out = kind === 'network' ? [...b.net.values()] : [...b.console];
    if (clear) { if (kind === 'network') b.net.clear(); else b.console = []; }
    return {attached: attached.has(tabId), entries: out};
  },
  async watch({tabId}) { await usableTab(tabId); await attach(tabId); return true; },
  async download({url, timeout}) {
    if (!/^https?:/.test(url)) refuse(url);
    const id = await chrome.downloads.download({url, conflictAction: 'uniquify'});
    const end = Date.now() + (timeout || 120000);
    while (Date.now() < end) {
      const [it] = await chrome.downloads.search({id});
      if (it && it.state === 'complete') {
        events.downloads = events.downloads.filter(d => d.id !== id);
        return {filename: it.filename, bytes: it.fileSize};
      }
      if (it && it.state === 'interrupted') throw new Error('download failed: ' + it.error);
      await sleep(250);
    }
    throw new Error('download still running after timeout');
  },
  async release() { await releaseAll(); return true; },
  // plan: how to answer dialogs during the next command (null clears it); accept: answer the one waiting in tabId;
  // neither: what's waiting there
  async dialog({tabId, accept, text, plan, limit}) {
    if (limit) dialogTimeout = limit * 1000;
    if (plan !== undefined) {
      dialogPlan = plan ? {accept: !!plan.accept, text: plan.text ?? null, until: Date.now() + 300000} : null;
      if (tabId == null) return true;
    }
    await ourTab(tabId);
    const d = dialogs.get(tabId);
    if (accept === undefined) return d ? pubDialog(d) : null;
    if (!d) return null;
    dialogs.delete(tabId);
    clearTimeout(d.timer);
    await answerDialog(tabId, accept, accept && d.type === 'prompt' ? (text ?? d.default) : null);
    return pubDialog(d);
  },
};

async function releaseAll() {
  await stopGlow();
  for (const tabId of [...attached]) { try { await chrome.debugger.detach({tabId}); } catch (e) {} }
  attached.clear();
}
function pauseNow(why) {
  releaseAll();
  if (ws) {
    if (ws.readyState === WebSocket.OPEN) { try { ws.send(JSON.stringify({type: 'stopped', why})); } catch (e) {} }
    try { ws.close(); } catch (e) {}
  }
  setState('paused', why);
}

// ------------------------------------------------------------------ connection
async function onMessage(sock, token, cnonce, raw) {
  let m;
  try { m = JSON.parse(raw); } catch (e) { return; }
  if (typeof m.setup === 'string' && m.setup && m.setup.length <= 80 && m.setup !== setupCmd) {
    setupCmd = m.setup;
    chrome.storage.local.set({setupCmd}).catch(() => {});
  }
  if (m.type === 'challenge') {
    if (!token || !safeEqual(m.proof, await hmac(token, 'server:' + cnonce))) {  // the daemon has another token
      if (m.pairing) { sock.send(JSON.stringify({type: 'pair_request', version: VERSION})); return; }
      setState('denied', `the daemon on this port has a different token: run \`${setupCmd}\` to pair again`);
      sock.close();
      return;
    }
    sock.send(JSON.stringify({type: 'auth', proof: await hmac(token, 'client:' + m.snonce), version: VERSION,
                              ua: navigator.userAgent}));
  } else if (m.type === 'ready') {
    if (typeof m.group === 'string' && m.group && m.group.length <= 40 && m.group !== GROUP_TITLE) {
      GROUP_TITLE = m.group;  // the daemon names the agent's group (an existing one keeps its title)
      chrome.storage.local.set({group: m.group}).catch(() => {});
    }
    authed = true; retry = 1000; setState('ready');
  } else if (m.type === 'pair_offer') {
    // the daemon offers pairing (its setup command is waiting): ask the human, never accept on our own
    pairing = {sock, code: String(m.code || '')};
    setState('pairing', 'approve code ' + pairing.code);
    if (!shownCodes.has(pairing.code)) {
      shownCodes.add(pairing.code);
      chrome.tabs.create({url: chrome.runtime.getURL('popup.html') + '#pair', active: true}).catch(() => {});
    }
  } else if (m.type === 'pair_token') {
    pairing = null;
    if (typeof m.token === 'string' && m.token.length >= 16) {
      await chrome.storage.local.set({token: m.token, paused: false});  // storage listener reconnects with it
    }
  } else if (m.type === 'denied') {
    setState(token ? 'denied' : 'unpaired', m.why || `not paired: run \`${setupCmd}\` on this computer`);
  } else if (m.type === 'cmd' && authed) {
    let res;
    try {
      const fn = OPS[m.op];
      if (!fn) throw new Error('unknown op ' + m.op);
      const params = m.params || {};
      let result;
      if (PAGE_OPS.has(m.op) && params.tabId != null) {  // a dialog that opens meanwhile freezes the page: stop
        let rej;
        const stop = new Promise((_, r) => { rej = r; });
        if (!dialogWaiters.has(params.tabId)) dialogWaiters.set(params.tabId, new Set());
        dialogWaiters.get(params.tabId).add(rej);
        const work = fn(params);
        work.catch(() => {});
        try { result = await Promise.race([work, stop]); } finally { dialogWaiters.get(params.tabId)?.delete(rej); }
      } else result = await fn(params);
      res = {type: 'res', id: m.id, ok: true, result};
    } catch (e) {
      res = {type: 'res', id: m.id, ok: false, error: String((e && e.message) || e)};
    }
    if (events.newTabs.length || events.downloads.length || events.dialogs.length) {
      res.events = {newTabs: events.newTabs.splice(0), downloads: events.downloads.splice(0), newTabOpeners: events.openers,
                    dialogs: events.dialogs.splice(0)};
      events.openers = {};
    }
    if (sock.readyState === WebSocket.OPEN) { try { sock.send(JSON.stringify(res)); } catch (e) {} }
  }
}

async function connect() {
  if (ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
  const c = await cfg();
  if (c.paused) { setState('paused', detail || 'press Resume in the popup'); return; }
  let sock;
  try { sock = new WebSocket(`ws://127.0.0.1:${c.port}/ext`); } catch (e) { schedule(); return; }
  ws = sock; authed = false;
  const cnonce = rand();
  sock.onopen = () => sock.send(JSON.stringify({type: 'hello', cnonce, version: VERSION, pair: !c.token}));
  sock.onmessage = ev => onMessage(sock, c.token, cnonce, ev.data);
  sock.onclose = () => {
    if (pairing && pairing.sock === sock) pairing = null;
    if (ws !== sock) return;
    ws = null; authed = false;
    releaseAll();
    if (!['denied', 'paused', 'unpaired'].includes(state)) setState('waiting', 'Provenance Browser daemon not running');
    if (state !== 'paused') schedule();
  };
  sock.onerror = () => {};
}
function schedule() {
  clearTimeout(timer);
  // the storage call counts as extension activity, so the worker stays up while it retries
  timer = setTimeout(async () => { await chrome.storage.local.get('port'); connect(); }, retry);
  retry = Math.min(Math.round(retry * 1.5), state === 'denied' ? 30000 : state === 'unpaired' ? 8000 : 5000);
}
setInterval(() => { if (ws && ws.readyState === WebSocket.OPEN && authed) ws.send('{"type":"ping"}'); }, 20000);

chrome.alarms.create('reconnect', {periodInMinutes: 0.5});
chrome.alarms.onAlarm.addListener(a => { if (a.name === 'reconnect') connect(); });
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.storage.onChanged.addListener((ch, area) => {
  if (area !== 'local' || !(ch.token || ch.port || ch.paused)) return;
  retry = 1000;
  if (ch.paused && ch.paused.newValue) { pauseNow('stopped from the popup'); return; }
  if (ws) { const s = ws; ws = null; try { s.close(); } catch (e) {} }
  setState('waiting');
  connect();
});
chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
  if (msg && msg.type === 'status') {
    ourTabs().then(tabs => reply({state, detail, tabs: tabs.length, attached: attached.size, version: VERSION,
                                  pairCode: pairing ? pairing.code : '', group: GROUP_TITLE, setupCmd}));
    return true;
  }
  const own = !!(_sender && _sender.url && _sender.url.startsWith(chrome.runtime.getURL('')));  // our pages only
  if (msg && msg.type === 'pairApprove' && own) {  // the human clicked Approve on the extension's own page
    const ok = !!(pairing && pairing.code === msg.code && pairing.sock.readyState === WebSocket.OPEN);
    if (ok) pairing.sock.send(JSON.stringify({type: 'pair_accept', code: pairing.code}));
    reply(ok);
    return;
  }
  if (msg && msg.type === 'pairIgnore' && own) {
    if (pairing) { try { pairing.sock.close(); } catch (e) {} pairing = null; }
    setState('unpaired', 'pairing ignored');
    reply(true);
    return;
  }
  if (msg && msg.type === 'release') { releaseAll().then(() => reply(true)); return true; }
});
connect();
