// SMC Tab Volume: links Chrome to the SMC-Mixer bridge (ws://127.0.0.1:47913).
// Bridge -> extension: {type:"set", tab, v}     Extension -> bridge: {type:"state", windows:[...]}, {type:"click", tab}
const WS_URL = "ws://127.0.0.1:47913";
let ws = null, backoff = 1000, reconnectTimer = null;
let vols = {};          // tabId -> volume 0..1  (kept in session storage so a service worker restart keeps them)
let capture = {};       // tabId -> true when the tab is in capture mode
let found = {};         // tabId -> how many players/audio graphs the page script reported
const ready = (async () => {
  const s = await chrome.storage.session.get(["vols", "capture"]);
  vols = s.vols || {}; capture = s.capture || {};
  // Tab volumes handed over by the run that was just reloaded: session storage is wiped by an extension reload,
  // but tab ids aren't, so without this every tab the mixer had turned down was forgotten (and reported as 100%).
  const { carry } = await chrome.storage.local.get("carry");
  if (carry) {
    await chrome.storage.local.remove("carry");
    if (Date.now() - carry.t < 60000) { vols = { ...carry.vols, ...vols }; chrome.storage.session.set({ vols, capture }).catch(() => {}); }
  }
})().catch(() => {});
const persist = () => chrome.storage.session.set({ vols, capture }).catch(() => {});

// ---------- bridge link ----------
function connect() {
  clearTimeout(reconnectTimer); reconnectTimer = null;
  if (ws && ws.readyState <= 1) return;
  try { ws = new WebSocket(WS_URL); } catch (e) { return retry(); }
  ws.onopen = () => { backoff = 1000; queueState(0); };
  ws.onmessage = e => { let m; try { m = JSON.parse(e.data); } catch (x) { return; } onBridge(m); };
  ws.onclose = () => { ws = null; retry(); };
  ws.onerror = () => {};
}
function retry() { if (!reconnectTimer) { reconnectTimer = setTimeout(connect, backoff); backoff = Math.min(backoff * 2, 15000); } }
function send(m) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(m)); }
setInterval(() => send({ type: "ping" }), 20000);
chrome.alarms.create("smc-keepalive", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => connect());

async function onBridge(m) {
  await ready;
  if (m.type === "set" && Number.isInteger(m.tab)) {
    vols[m.tab] = Math.max(0, Math.min(1, +m.v)); persist(); applyTab(m.tab);
    queueState();        // so the bridge's copy of this tab's volume (shown in the Launcher) follows; sent once the fader rests
  } else if (m.type === "media" && Number.isInteger(m.tab)) {
    await pageVol(m.tab, capture[m.tab] ? 1 : (vols[m.tab] ?? 1));   // makes sure the page scripts are in place
    for (const fid of await frameIds(m.tab))
      chrome.tabs.sendMessage(m.tab, { type: "media", cmd: m.cmd }, { frameId: fid }).catch(() => {});
  } else if (m.type === "mute" && Number.isInteger(m.tab)) {
    chrome.tabs.update(m.tab, { muted: !!m.muted }).catch(() => {});
  } else if (m.type === "close_tab" && Number.isInteger(m.tab)) {
    chrome.tabs.remove(m.tab).catch(() => {});
  } else if (m.type === "reload") {
    await chrome.storage.local.set({ carry: { vols, t: Date.now() } }).catch(() => {});   // picked up by `ready` after the reload
    chrome.runtime.reload();
  } else if (m.type === "state?") queueState(0);
}

// ---------- tab + window state for the bridge ----------
let stateTimer = null;
function queueState(delay = 200) { clearTimeout(stateTimer); stateTimer = setTimeout(sendState, delay); }
async function sendState() {
  await ready;
  const wins = await chrome.windows.getAll({ populate: true, windowTypes: ["normal", "popup", "app"] });
  send({
    type: "state",
    version: chrome.runtime.getManifest().version,
    windows: wins.map(w => ({
      id: w.id, state: w.state, focused: w.focused, left: w.left, top: w.top, width: w.width, height: w.height,
      tabs: (w.tabs || []).map(t => ({
        id: t.id, title: t.title || "", url: t.url || "", active: t.active, audible: !!t.audible, muted: !!(t.mutedInfo && t.mutedInfo.muted),
        vol: vols[t.id] ?? 1, mode: capture[t.id] ? "capture" : "page", found: found[t.id] ?? null
      }))
    }))
  });
}
chrome.tabs.onCreated.addListener(() => queueState());
const forget = id => { for (const m of [found, inflight, dirty, frameCache, injected]) delete m[id]; clearTimeout(badgeTimers[id]); delete badgeTimers[id]; };
chrome.tabs.onRemoved.addListener(id => { delete vols[id]; forget(id); if (capture[id]) stopCapture(id); persist(); queueState(); });
// Chrome swaps a tab for a new one (a prerendered page, a discarded tab coming back): its volume moves with it
chrome.tabs.onReplaced.addListener((added, removed) => {
  if (removed in vols) { vols[added] = vols[removed]; delete vols[removed]; }
  forget(removed);
  if (capture[removed]) stopCapture(removed);
  persist(); applyTab(added); queueState();
});
chrome.tabs.onUpdated.addListener((id, ch) => {
  if ("audible" in ch || "title" in ch || "url" in ch || "mutedInfo" in ch || ch.status === "complete") queueState();
  if (ch.audible === true || ch.status === "complete") applyTab(id);
});
chrome.tabs.onAttached.addListener(() => queueState());
chrome.tabs.onDetached.addListener(() => queueState());
chrome.windows.onRemoved.addListener(() => queueState());
chrome.windows.onBoundsChanged.addListener(() => queueState(400));

// a "click" is any way of picking a tab: switching to it, focusing its window, or clicking inside the page
chrome.tabs.onActivated.addListener(({ tabId }) => { send({ type: "click", tab: tabId }); queueState(); });
chrome.windows.onFocusChanged.addListener(async winId => {
  queueState();
  if (winId === chrome.windows.WINDOW_ID_NONE) return;
  const [t] = await chrome.tabs.query({ active: true, windowId: winId });
  if (t) send({ type: "click", tab: t.id });
});

// ---------- applying a tab's volume ----------
// A fader sends dozens of values a second. Only the newest one per tab matters, so while one is being
// applied, later ones just mark the tab dirty and the loop picks up the latest value when it finishes.
const inflight = {}, dirty = {}, frameCache = {}, injected = {}, badgeTimers = {};
async function applyTab(tabId) {
  await ready;
  if (inflight[tabId]) { dirty[tabId] = true; return; }
  inflight[tabId] = true;
  try {
    do {
      dirty[tabId] = false;
      const v = vols[tabId] ?? 1;
      if (capture[tabId]) { offscreenMsg({ type: "gain", tabId, v }); await pageVol(tabId, 1); }
      else found[tabId] = await pageVol(tabId, v);
    } while (dirty[tabId]);
  } finally { inflight[tabId] = false; }
  scheduleBadge(tabId);
}
async function frameIds(tabId) {
  const c = frameCache[tabId];
  if (c && Date.now() - c.t < 3000) return c.ids;
  let ids = [0];
  try { ids = ((await chrome.webNavigation.getAllFrames({ tabId })) || []).map(f => f.frameId); } catch (e) {}
  frameCache[tabId] = { ids, t: Date.now() };
  return ids;
}
chrome.webNavigation.onCommitted.addListener(d => { delete frameCache[d.tabId]; if (d.frameId === 0) delete injected[d.tabId]; });
// send the factor to every frame of the tab; returns how many players/audio graphs it reached
async function pageVol(tabId, v) {
  const ids = await frameIds(tabId);
  let n = 0, missing = 0;
  await Promise.all(ids.map(fid => chrome.tabs.sendMessage(tabId, { type: "vol", v }, { frameId: fid })
    .then(r => { n += (r && r.n) || 0; }).catch(() => { missing++; })));
  if (missing && !injected[tabId]) {                  // tab opened before the extension was installed: inject once
    injected[tabId] = true;
    try {
      await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["taps.js", "page.js"], world: "MAIN" });
      await chrome.scripting.executeScript({ target: { tabId, allFrames: true }, files: ["relay.js"] });
      delete frameCache[tabId];
      return pageVol(tabId, v);
    } catch (e) {}
  }
  return n;
}
function scheduleBadge(tabId) {
  clearTimeout(badgeTimers[tabId]);
  badgeTimers[tabId] = setTimeout(async () => {
    const v = vols[tabId] ?? 1;
    if (capture[tabId]) return badge(tabId, v, true);
    let audible = false;
    try { audible = (await chrome.tabs.get(tabId)).audible; } catch (e) { return; }
    badge(tabId, v, false, v !== 1 && audible && found[tabId] === 0);
  }, 300);
}
function badge(tabId, v, captured, unreachable) {
  const text = unreachable ? "!" : v === 1 && !captured ? "" : String(Math.round(v * 100));
  chrome.action.setBadgeText({ tabId, text }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ tabId, color: unreachable ? "#c0392b" : captured ? "#7a4fb5" : "#b86e00" }).catch(() => {});
  chrome.action.setTitle({ tabId, title: unreachable
    ? "SMC Tab Volume\nThe mixer can't reach this tab's sound. Click to switch it to capture mode."
    : captured ? "SMC Tab Volume\nCapture mode is on. Click to switch back."
    : "SMC Tab Volume\nClick to switch this tab to capture mode (for sound the mixer can't reach)" }).catch(() => {});
}

// pages ask for their volume on load; clicks inside pages count as picking the tab
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m || m.target === "offscreen") return;
  const tabId = sender.tab && sender.tab.id;
  if (m.type === "hello" && tabId != null) {
    ready.then(() => reply({ v: capture[tabId] ? 1 : (vols[tabId] ?? null) }));   // null: nothing on record, the page stays as it is
    return true;
  }
  if (m.type === "click" && tabId != null) send({ type: "click", tab: tabId });
  if (m.type === "hand" && tabId != null) send({ type: "hand", tab: tabId });
});

// ---------- capture fallback (Chrome only allows it after a click on the icon or the shortcut) ----------
async function ensureOffscreen() {
  const has = await chrome.runtime.getContexts({ contextTypes: ["OFFSCREEN_DOCUMENT"] });
  if (!has.length) await chrome.offscreen.createDocument({ url: "offscreen.html", reasons: ["USER_MEDIA"], justification: "Apply the mixer's volume to a captured tab" });
}
function offscreenMsg(m) { return chrome.runtime.sendMessage({ ...m, target: "offscreen" }).catch(() => {}); }
async function stopCapture(tabId) { delete capture[tabId]; persist(); await offscreenMsg({ type: "stop", tabId }); }
async function toggleCapture(tab) {
  await ready;
  if (!tab || tab.id == null) return;
  if (capture[tab.id]) { await stopCapture(tab.id); applyTab(tab.id); queueState(); return; }
  try {
    await ensureOffscreen();
    const streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tab.id });
    await offscreenMsg({ type: "start", tabId: tab.id, streamId, v: vols[tab.id] ?? 1 });
    capture[tab.id] = true; persist();
    applyTab(tab.id); queueState();
  } catch (e) {
    chrome.action.setBadgeText({ tabId: tab.id, text: "x" }).catch(() => {});
    console.warn("capture failed", e);
  }
}
chrome.action.onClicked.addListener(tab => toggleCapture(tab));
chrome.commands.onCommand.addListener(async cmd => {
  if (cmd !== "toggle-capture") return;
  const [t] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  toggleCapture(t);
});

chrome.runtime.onStartup.addListener(connect);
// After an install, update or reload, tabs that were already open still run the previous copy of the page scripts,
// which can't talk to this one. Put a fresh relay into each so clicks and volumes reach them straight away.
chrome.runtime.onInstalled.addListener(async () => {
  connect();
  await ready;
  for (const t of await chrome.tabs.query({ discarded: false })) {
    if (!/^(https?|file):/.test(t.url || "")) continue;
    injected[t.id] = true;
    chrome.scripting.executeScript({ target: { tabId: t.id, allFrames: true }, files: ["taps.js", "page.js"], world: "MAIN" })
      .then(() => chrome.scripting.executeScript({ target: { tabId: t.id, allFrames: true }, files: ["relay.js"] }))
      .then(() => { delete frameCache[t.id]; if (t.id in vols) applyTab(t.id); })
      .catch(() => {});
  }
});
connect();
