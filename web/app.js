(() => {
"use strict";

/* ---------- default layout (matches the file the bridge ships with) ---------- */
const DEFAULT_TOML = `[device]
port_match = "SMC-Mixer"
[strips]
strip1 = { target = "master", step = 0.01 }
strip2 = { target = "monitor:1", step = 0.01 }
strip3 = { target = "monitor:2", step = 0.01 }
strip4 = { target = "monitor:3", step = 0.01 }
strip5 = { target = "tab", step = 0.01 }
strip6 = { target = "tab", step = 0.01 }
strip7 = { target = "tab", step = 0.01 }
strip8 = { target = "Spotify.exe", step = 0.01 }
[faders]
[knobs]
[buttons]
mute1 = { action = "mute", target = "strip:1" }
mute2 = { action = "mute", target = "strip:2" }
mute3 = { action = "mute", target = "strip:3" }
mute4 = { action = "mute", target = "strip:4" }
mute5 = { action = "mute", target = "strip:5" }
mute6 = { action = "mute", target = "strip:6" }
mute7 = { action = "mute", target = "strip:7" }
mute8 = { action = "mute", target = "strip:8" }
select5 = { action = "pick_tab", strip = 5 }
select6 = { action = "pick_tab", strip = 6 }
select7 = { action = "pick_tab", strip = 7 }
rewind = { action = "media", key = "previous", app = "Spotify.exe" }
forward = { action = "media", key = "next", app = "Spotify.exe" }
stop = { action = "media", key = "stop" }
play = { action = "media", key = "play_pause" }
record = { action = "media", key = "play_pause", app = "Spotify.exe" }
bank_left = { action = "keys", keys = "ctrl+win+left" }
bank_right = { action = "keys", keys = "ctrl+win+right" }
`;

/* ---------- control catalogue (Mackie Control addresses) ---------- */
const C = {}; const ORDER = [];
const add = (id, kind, name, midi, seen, extra = {}) => { C[id] = { id, kind, name, midi, seen, ...extra }; ORDER.push(id); };
for (let i = 1; i <= 8; i++) add(`fader${i}`, "fader", `Fader ${i}`, `Pitch bend, channel ${i}`, i === 1, { strip: i });
for (let i = 1; i <= 8; i++) add(`knob${i}`, "knob", `Knob ${i}`, `CC ${15 + i}, relative`, i === 1, { strip: i });
const ROWS = [["mute", "M", 16, "Mute"], ["solo", "S", 8, "Solo"], ["rec", "R", 0, "Rec"], ["select", "", 24, "Select"]];
for (let i = 1; i <= 8; i++) for (const [p, glyph, base, label] of ROWS)
  add(`${p}${i}`, "button", `${label} ${i}`, `Note ${base + i - 1}`, i === 1 && p !== "select", { strip: i, glyph });
const TRANSPORT = [
  ["play", "Play", 94, "play", true], ["stop", "Cue / Stop", 93, "pause", true], ["record", "Record", 95, "rec", true],
  ["rewind", "Rewind", 91, "prev", true], ["forward", "Forward", 92, "next", true],
  ["bank_left", "Bank left", 46, "dleft", true], ["bank_right", "Bank right", 47, "dright", true]];
const NAV = [["up", "Up", 96, "up"], ["down", "Down", 97, "down"], ["left", "Left", 98, "left"], ["right", "Right", 99, "right"]];
for (const [id, n, note, icon, seen] of TRANSPORT) add(id, "button", n, `Note ${note}`, seen, { icon });
for (const [id, n, note, icon] of NAV) add(id, "button", n, `Note ${note}`, false, { icon });
const sectionOf = id => (C[id]?.kind === "fader" || /^fader\d/.test(id)) ? "faders" : (C[id]?.kind === "knob" || /^knob\d$/.test(id)) ? "knobs" : "buttons";

const ICONS = {
  play: '<path d="M4 2l10 6-10 6z"/>', pause: '<path d="M3 2h4v12H3zM9 2h4v12H9z"/>', rec: '<circle cx="8" cy="8" r="5.5"/>',
  prev: '<path d="M2 2h2v12H2zM14 2v12L5 8z"/>', next: '<path d="M12 2h2v12h-2zM2 2v12l9-6z"/>',
  dleft: '<path d="M8 2v12L1 8zM15 2v12L8 8z"/>', dright: '<path d="M8 2v12l7-6zM1 2v12l7-6z"/>',
  up: '<path d="M8 3l6 10H2z"/>', down: '<path d="M8 13L2 3h12z"/>', left: '<path d="M3 8l10-6v12z"/>', right: '<path d="M13 8L3 14V2z"/>',
  sel: '<rect x="3.5" y="3.5" width="9" height="9" rx="1" fill="none" stroke="currentColor" stroke-width="1.6"/>',
  sun: '<circle cx="8" cy="8" r="3"/><path d="M8 0.5v2.5M8 13v2.5M0.5 8H3M13 8h2.5M2.7 2.7l1.8 1.8M11.5 11.5l1.8 1.8M2.7 13.3l1.8-1.8M11.5 4.5l1.8-1.8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>'};
const svg = n => `<svg viewBox="0 0 16 16" aria-hidden="true">${ICONS[n]}</svg>`;

/* ---------- tiny TOML subset (what the bridge uses) ---------- */
function stripComment(line) {
  let q = null;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (q) { if (c === "\\" && q === '"') { i++; continue; } if (c === q) q = null; }
    else if (c === '"' || c === "'") q = c;
    else if (c === "#") return line.slice(0, i);
  }
  return line;
}
function parseValue(s) {
  let i = 0;
  const ws = () => { while (i < s.length && /\s/.test(s[i])) i++; };
  const val = () => {
    ws(); const c = s[i];
    if (c === "{") {
      i++; const o = {}; ws(); if (s[i] === "}") { i++; return o; }
      while (i < s.length) {
        ws(); const m = /^[A-Za-z0-9_]+/.exec(s.slice(i)); if (!m) throw new Error("bad key");
        i += m[0].length; ws(); if (s[i] !== "=") throw new Error("expected =");
        i++; o[m[0]] = val(); ws();
        if (s[i] === ",") { i++; continue; } if (s[i] === "}") { i++; return o; }
        throw new Error("bad table");
      }
      throw new Error("unterminated table");
    }
    if (c === "[") {
      i++; const arr = []; ws(); if (s[i] === "]") { i++; return arr; }
      while (i < s.length) {
        arr.push(val()); ws();
        if (s[i] === ",") { i++; ws(); if (s[i] === "]") { i++; return arr; } continue; }
        if (s[i] === "]") { i++; return arr; }
        throw new Error("bad list");
      }
      throw new Error("unterminated list");
    }
    if (c === '"') {
      i++; let r = "";
      while (i < s.length && s[i] !== '"') {
        if (s[i] === "\\") { i++; const e = s[i]; r += ({ n: "\n", t: "\t", "\\": "\\", '"': '"' })[e] ?? e; }
        else r += s[i];
        i++;
      }
      if (s[i] !== '"') throw new Error("unterminated string");
      i++; return r;
    }
    if (c === "'") { i++; const j = s.indexOf("'", i); if (j < 0) throw new Error("unterminated string"); const r = s.slice(i, j); i = j + 1; return r; }
    const m = /^[^,}\]\s]+/.exec(s.slice(i)); if (!m) throw new Error("missing value");
    i += m[0].length; const t = m[0];
    if (t === "true") return true; if (t === "false") return false;
    const n = Number(t); return Number.isNaN(n) ? t : n;
  };
  return val();
}
function parseToml(text) {
  const out = {}; let sec = null; const problems = [];
  text.split(/\r?\n/).forEach((raw, n) => {
    const line = stripComment(raw).trim(); if (!line) return;
    let m = line.match(/^\[([A-Za-z0-9_]+)\]$/);
    if (m) { sec = out[m[1]] ??= {}; return; }
    if (!sec) return;
    m = line.match(/^([A-Za-z0-9_]+)\s*=\s*(.+)$/);
    if (!m) return;
    try { sec[m[1]] = parseValue(m[2]); } catch (e) { problems.push(`line ${n + 1}: ${e.message}`); }
  });
  return { data: out, problems };
}
const tomlStr = s => '"' + String(s).replace(/\\/g, "\\\\").replace(/"/g, '\\"') + '"';
// Lists and nested tables (hold = { action = "hibernate", secs = 3 }, order = ["2133x1333", ...]) are written as
// TOML too. They used to come out as the text "[object Object]", which wiped them the next time the page saved.
const tomlVal = v => Array.isArray(v) ? "[" + v.map(tomlVal).join(", ") + "]"
  : v && typeof v === "object" ? inline(v)
  : typeof v === "boolean" ? String(v) : typeof v === "number" ? String(Math.round(v * 10000) / 10000) : tomlStr(v);
const KNOWN_SECTIONS = ["device", "strips", "faders", "knobs", "buttons"];
function inline(o) {
  const keys = ["action", ...Object.keys(o).filter(k => k !== "action")].filter(k => o[k] != null && o[k] !== "");
  return "{ " + keys.map(k => `${k} = ${tomlVal(o[k])}`).join(", ") + " }";
}
function serialize(cfg) {
  const L = [
    "# SMC-Mixer mapping. Edited by SMC Launcher / Claude; the bridge reloads it within a second of saving.",
    "# Control names: python smc_bridge.py --learn (stop the bridge first).",
    "# targets: \"master\", \"mic\", \"focused\", \"monitor:N\", \"device:<name part>\", \"window:<title part>\", \"tab\", \"strip:N\", or \"App.exe\"",
    "# strips: fader N sets the volume 0-100%, knob N nudges it by step per click; moving the fader snaps back to it",
    "# \"tab\" strips control the Chrome tab picked with their Select button",
    "", "[device]", `connection = ${tomlStr(cfg.device?.connection || "auto")}`, `port_match = ${tomlStr(cfg.device?.port_match || "SMC-Mixer")}`];
  for (const k of Object.keys(cfg.device || {}).sort()) if (!["connection", "port_match"].includes(k) && cfg.device[k] != null) L.push(`${k} = ${tomlVal(cfg.device[k])}`);
  L.push("", "[strips]");
  for (let n = 1; n <= 8; n++) { const s = cfg.strips?.[`strip${n}`]; if (s && s.target) L.push(`strip${n} = ${inline({ target: s.target, step: s.step ?? 0.01, curve: s.curve ?? 2, knob: s.knob })}`); }
  for (const sec of ["faders", "knobs", "buttons"]) {
    L.push("", `[${sec}]`);
    const s = cfg[sec] || {};
    const ids = [...ORDER.filter(id => sectionOf(id) === sec && s[id]), ...Object.keys(s).filter(k => !C[k]).sort()];
    for (const id of ids) if (s[id] && s[id].action && s[id].action !== "none") L.push(`${id} = ${inline(s[id])}`);
  }
  // Sections the Launcher has no editor for ([monitors] order, anything added by hand) pass through untouched.
  // They used to be dropped on save, which reset the monitor numbering.
  for (const sec of Object.keys(cfg).filter(k => !KNOWN_SECTIONS.includes(k)).sort()) {
    const s = cfg[sec]; if (!s || typeof s !== "object" || Array.isArray(s)) continue;
    L.push("", `[${sec}]`);
    for (const k of Object.keys(s).sort()) if (s[k] != null) L.push(`${k} = ${tomlVal(s[k])}`);
  }
  return L.join("\n") + "\n";
}

/* ---------- state ---------- */
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} }
};
let cfg = parseToml(DEFAULT_TOML).data;
let savedText = null;            // what is on the PC as of last load/save
let selected = "fader1";
let tab = null;
let conn = "checking";
let autosave = store.get("smc-autosave") !== "off";
let currentView = "mapping";
const draft = store.get("smc-draft2");
if (draft) { try { const d = JSON.parse(draft); if (d && d.faders) cfg = d; } catch {} }

const get = id => (cfg[sectionOf(id)] ||= {})[id];
const stripN = id => { const m = /^(fader|knob)(\d)$/.exec(id); return m ? +m[2] : null; };
const getStrip = n => n ? (cfg.strips ||= {})[`strip${n}`] : null;
function setStrip(n, s) {
  const S = cfg.strips ||= {};
  if (!s) delete S[`strip${n}`];
  else { S[`strip${n}`] = s; delete (cfg.faders ||= {})[`fader${n}`]; delete (cfg.knobs ||= {})[`knob${n}`]; }
  changed();
}
function setAction(id, a) {
  const sec = cfg[sectionOf(id)] ||= {};
  const n = stripN(id); if (n && getStrip(n)) delete cfg.strips[`strip${n}`];   // a strip owns both its knob and fader
  const hold = sec[id]?.hold;       // press-and-hold has no editor here: keep it when the normal press is edited
  if (!a || a.action === "none") delete sec[id]; else sec[id] = hold && a.hold === undefined ? { ...a, hold } : a;
  changed();
}
// settings every ask_claude button shares live in [voice]; a button itself only keeps where it asks
const askAll = a => ({ ...cfg.voice, ...a });
function setAsk(vals) {
  const v = cfg.voice ||= {};
  for (const k of Object.keys(vals)) {
    if (vals[k] === undefined) delete v[k]; else v[k] = vals[k];
    for (const b of Object.values(cfg.buttons || {})) if (b?.action === "ask_claude") delete b[k];
  }
  changed();
}
let live = null;
function changed() {
  store.set("smc-draft2", JSON.stringify(cfg));
  renderDevice(); renderDirty(); renderToml();
  scheduleSave();
}

/* ---------- labels ---------- */
const MEDIA = { play_pause: "Play / pause", next: "Next track", previous: "Previous track", stop: "Stop", vol_up: "Volume up", vol_down: "Volume down", vol_mute: "Mute all" };
function tgtLabel(t) {
  if (!t) return "?";
  if (t === "master") return "Master"; if (t === "mic") return "Mic"; if (t === "focused") return "Focused app";
  if (t === "tab") return "Picked tab";
  let sm = /^strip:(\d+)$/i.exec(t); if (sm) return `Strip ${sm[1]}`;
  let m = /^monitor:(\d+)$/i.exec(t); if (m) return `Monitor ${m[1]}`;
  m = /^device:(.*)$/i.exec(t); if (m) return m[1].replace(/\s*\(.*\)\s*$/, "") || m[1];
  m = /^window:(.*)$/i.exec(t); if (m) return `"${m[1]}" window`;
  return t.replace(/\.exe$/i, "");
}
const pct = v => v == null ? "–" : Math.round(v * 100) + "%";
// fader response: volume = position ** curve (2 = audio taper: halfway gives 25%)
const CURVES = [[1, "Linear: halfway = 50%"], [1.5, "Gentle: halfway = 35%"], [2, "Audio: halfway = 25%"], [3, "Fine low end: halfway = 13%"]];
const curveOf = n => getStrip(n)?.curve ?? 2;
const faderVol = (f, n) => Math.pow(f, curveOf(n));
const appShort = a => (a || "").replace(/\.exe$/i, "");
// players that show up in Windows' media controls; matched by name, so "Chrome" also catches a YouTube tab
const MEDIA_APPS = [["", "Whichever app Windows picks"], ["Spotify.exe", "Spotify"], ["Chrome", "Chrome"], ["MSEdge", "Edge"]];
const mediaKeys = app => app ? [["play_pause", "Play / pause"], ["next", "Next track"], ["previous", "Previous track"], ["stop", "Stop"]] : Object.entries(MEDIA);
function mediaAppField(app) {
  app = app || ""; const known = MEDIA_APPS.some(([v]) => v === app);
  return `<div class="fieldrow"><label class="field"><span>Send to</span><select id="mediaApp">${MEDIA_APPS.map(([v, n]) => `<option value="${v}"${v === app ? " selected" : ""}>${n}</option>`).join("")}<option value="__other"${known ? "" : " selected"}>Another app</option></select></label>
    <label class="field" id="mediaAppOtherWrap"${known ? " hidden" : ""}><span>App name</span><input type="text" class="mono" id="mediaAppOther" value="${known ? "" : esc(app)}" placeholder="AppleMusic"></label></div>`;
}
const prettyKeys = k => (k || "").split("+").map(p => p === "plus" ? "=" : p === "minus" ? "-" : p.length === 1 ? p.toUpperCase() : p[0].toUpperCase() + p.slice(1)).join("+");
// what a strip is aimed at right now, by name: the tab title, app, monitor content or device
function stripName(n) {
  const st = getStrip(n); if (!st) return "";
  const lv = live?.strips?.[n];
  if (lv?.waiting) return "Click a tab…";
  const who = (lv?.controls || []).map(c => c.replace(/\.exe$/i, ""));
  if (lv && who.length) return who.join(", ");
  if (st.target === "tab") return "No tab picked";
  if (/^monitor:/i.test(st.target)) return lv ? "Nothing playing" : tgtLabel(st.target);
  return tgtLabel(st.target);
}
// the kind of target, shown on the line under the name
function stripKind(n) {
  const st = getStrip(n); if (!st) return "";
  const lv = live?.strips?.[n];
  if (lv?.picked && st.target !== "tab") return "Picked tab";
  if (st.target === "tab") return "Tab";
  if (/^monitor:/i.test(st.target)) return "M" + st.target.split(":")[1];
  if (/^device:/i.test(st.target)) return "Device";
  if (["master", "mic", "focused"].includes(st.target)) return tgtLabel(st.target);
  if (/^window:/i.test(st.target)) return "Window match";
  return "App";
}
function legend(id) {
  const t = legendBase(id), h = get(id)?.hold;
  return t && h?.action ? `${t} · hold ${h.secs ?? 3}s: ${h.action}` : t;
}
function legendBase(id) {
  const sn = stripN(id), st = getStrip(sn);
  if (st) {
    if (id.startsWith("fader")) return stripName(sn);
    if (st.knob?.action === "ask_level") return "Sound while you talk";
    if (st.knob?.action === "seek") return `Song ±${st.knob.step ?? 5} s`;
    if (st.knob?.action === "brightness") return `Brightness ±${st.knob.step ?? 2}%`;
    return `±${Math.round((st.step ?? 0.01) * 100)}%`;
  }
  const a = get(id); if (!a) return "";
  switch (a.action) {
    case "volume": return tgtLabel(a.target);
    case "volume_step": return "Vol " + tgtLabel(a.target);
    case "mute": return "Mute " + tgtLabel(a.target);
    case "media": {
      const pre = a.app ? appShort(a.app) + " " : "";
      return pre + (a.key ? (MEDIA[a.key] || a.key) : `${MEDIA[a.cw] || a.cw} / ${MEDIA[a.ccw] || a.ccw}`).replace(/^./, ch => pre ? ch.toLowerCase() : ch);
    }
    case "keys": return a.keys ? prettyKeys(a.keys) : (presetName(a.cw, a.ccw) || "Keys");
    case "scroll": return a.axis === "h" ? "Scroll sideways" : "Scroll";
    case "pick_tab": return `Pick tab for ${a.strip || C[id]?.strip || "?"}`;
    case "solo": return `Solo ${a.strip || C[id]?.strip || "?"}`;
    case "pause": return `Pause ${a.strip || C[id]?.strip || "?"}`;
    case "output_cycle": return live?.output ? `Output: ${live.output.replace(/\s*\(.*\)\s*$/, "")}` : "Next output";
    case "headphones_or_mute": {
      const hp = (live?.devices || []).find(d => d.toLowerCase().includes(String(a.device || "Headphones").toLowerCase()));
      return live && !hp ? `Mute ${a.strip || C[id]?.strip || "?"} (no headphones)` : "Headphones";
    }
    case "desktop_reset": return `Reset desktop ${a.desktop || 1}`;
    case "brightness": return `Brightness ${a.step < 0 ? "down" : "up"}`;
    case "repeat_answer": return "Repeat answer";
    case "ask_claude": return "Ask Claude" + ({ code: " Code", current: " (open chat)", chat: " (new chat)" }[a.app] || "") + (askAll(a).speak ? ", spoken" : "");
    case "wake_toggle": return `Hey Claude: ${live?.wake_enabled ? "on" : "off"}`;
    case "status_light_toggle": return `Claude light: ${live?.light_enabled === false ? "off" : "on"}`;
    case "status_light": return ({ waiting: "Claude: waiting on you", done: "Claude: done" })[live?.light] || "Claude status";
    case "run": return "Run " + (a.cmd || "").split(/[\\/ ]/).pop();
    case "open": return "Open " + (a.path || "").split(/[\\/]/).filter(Boolean).pop();
    default: return a.action;
  }
}

/* ---------- device render ---------- */
const dev = document.getElementById("device");
function capBtn(id, inner, cls = "") {
  return `<button type="button" class="ctl cap-btn ${cls}" data-id="${id}" aria-pressed="false" aria-label="${C[id].name}">${inner}</button>`;
}
function buildDevice() {
  const halves = [[1, 2, 3, 4], [5, 6, 7, 8]];
  const knobs = halves.map(h => `<div class="half" style="border:0;padding-block:0">${h.map(i =>
    `<div class="cell"><button type="button" class="ctl knob" data-id="knob${i}" aria-pressed="false" aria-label="Knob ${i}" style="--rot:181deg"><span class="kval" data-kval="${i}"></span></button><span class="takeover" data-led="knob${i}"></span><span class="legend" data-legend="knob${i}"></span></div>`).join("")}</div>`).join("");
  const strips = halves.map(h => `<div class="half">${h.map(i => `<div class="cell"><div class="strip">
      <button type="button" class="ctl fader" data-id="fader${i}" aria-pressed="false" aria-label="Fader ${i}"><span class="track"></span><span class="cap" style="--pos:45%"><span class="fpct" data-fpct="${i}"></span></span></button>
      <div class="btns">${ROWS.map(([p, g]) => capBtn(`${p}${i}`, g || svg("sel"))).join("")}</div>
    </div></div>`).join("")}</div>`).join("");
  const scrib = halves.map(h => `<div class="scribble">${h.map(i => `<div style="width:var(--sw);display:flex;flex-direction:column;align-items:center"><span class="legend" data-legend="fader${i}"></span><span class="legend sub" data-live="${i}"></span></div>`).join("")}</div>`).join('<div style="width:16px"></div>');
  const tp = TRANSPORT.map(([id, n, , icon]) => `<div class="item">${capBtn(id, svg(icon), "wide")}<span class="silk" data-legend="${id}"></span></div>`).join("");
  const nv = NAV.map(([id, n, , icon]) => `<div class="item">${capBtn(id, svg(icon), "wide")}<span class="silk" data-legend="${id}"></span></div>`).join("");
  const bri = `<div class="bri" title="Monitor brightness (DDC/CI)"><span class="bri-ico">${svg("sun")}</span><div class="bri-bars" data-bri></div></div>`;
  dev.innerHTML = `
    <div class="row">${knobs}<div class="side-col"><div class="hwbtn" title="BT (cap is misprinted SHIFT on this unit): turns the mixer's Bluetooth MIDI on/off and pairs it"><span class="modebtn"></span><span class="silk">BT</span></div><div class="hwbtn" title="SHIFT (cap is misprinted BT on this unit): hardware modifier. SHIFT + ▶ toggles DAW / CC mode; the bridge needs DAW mode, so ▶ should be dark"><span class="modebtn"></span><span class="silk">SHIFT</span></div></div></div>
    <div class="row" style="margin-top:8px">${strips}<div class="side-col">${bri}</div></div>
    <div class="row" style="margin-top:6px">${scrib}</div>
    <div class="bottom"><div class="group">${tp}</div><div class="group nav-grp">${nv}</div></div>`;
  dev.addEventListener("click", e => {
    if (playing) return;
    const b = e.target.closest(".ctl"); if (!b) return;
    select(b.dataset.id);
  });
  setupPlay();
}

/* ---------- virtual mixer: drive the bridge from the drawn controls (POST /api/sim) ---------- */
let playing = false;
const faderDrag = new Set();                                     // strips whose cap follows the mouse, not the live status
const sim = body => api("/api/sim", { method: "POST", body: JSON.stringify(body) }).catch(e => toast(`Virtual mixer: ${e.message}`));
function setPlay(on) {
  playing = on;
  const sw = document.getElementById("playSwitch");
  sw.setAttribute("aria-checked", String(on));
  document.getElementById("playHint").hidden = !on;
  dev.classList.toggle("play", on);
  renderDevice();
}
function setupPlay() {
  document.getElementById("playSwitch").onclick = () => setPlay(!playing);
  // faders: absolute, sent at most every 40 ms while dragging and once more on release
  dev.addEventListener("pointerdown", e => {
    if (!playing || e.button !== 0) return;
    const f = e.target.closest(".fader"), k = e.target.closest(".knob"), b = e.target.closest(".cap-btn");
    if (!f && !k && !b) return;
    e.preventDefault();
    const el = f || k || b; el.setPointerCapture(e.pointerId);
    if (f) faderGesture(f, e); else if (k) knobGesture(k, e); else buttonGesture(b, e);
  });
  dev.addEventListener("wheel", e => {
    if (!playing) return;
    const k = e.target.closest(".knob"); if (!k) return;
    e.preventDefault();
    sim({ kind: "knob", n: stripN(k.dataset.id), value: e.deltaY < 0 ? 1 : -1 });
  }, { passive: false });
}
function faderGesture(f, e) {
  const n = stripN(f.dataset.id), cap = f.querySelector(".cap"), r = f.getBoundingClientRect();
  const posAt = y => Math.min(1, Math.max(0, (r.bottom - y - 10) / (r.height * 0.9)));
  let pos = posAt(e.clientY), sent = null, timer = null;
  faderDrag.add(n); f.classList.add("drag");
  const show = () => { cap.style.setProperty("--pos", pos * 90 + "%"); const fp = dev.querySelector(`[data-fpct="${n}"]`); if (fp) { fp.textContent = pct(faderVol(pos, n)); fp.classList.remove("est"); } };
  const send = () => { timer = null; if (pos !== sent) { sent = pos; sim({ kind: "fader", n, value: +pos.toFixed(4) }); } };
  const queue = () => { show(); if (!timer) timer = setTimeout(send, 40); };
  queue();
  const move = ev => { pos = posAt(ev.clientY); queue(); };
  const up = () => {
    f.removeEventListener("pointermove", move); f.removeEventListener("pointerup", up); f.removeEventListener("pointercancel", up);
    clearTimeout(timer); send(); f.classList.remove("drag");
    setTimeout(() => faderDrag.delete(n), 400);                  // let the bridge's status catch up before it moves the cap again
  };
  f.addEventListener("pointermove", move); f.addEventListener("pointerup", up); f.addEventListener("pointercancel", up);
}
// knobs: drag up = clockwise, one click per 8 px; a click without dragging pushes the knob (knobN_push)
function knobGesture(k, e) {
  const n = stripN(k.dataset.id), y0 = e.clientY;
  let done = 0, moved = false, pend = 0, timer = null;
  const flush = () => { timer = null; if (pend) { sim({ kind: "knob", n, value: pend }); pend = 0; } };
  const move = ev => {
    const clicks = Math.trunc((y0 - ev.clientY) / 8);
    if (Math.abs(y0 - ev.clientY) > 3) moved = true;
    if (clicks !== done) { pend += clicks - done; done = clicks; if (!timer) timer = setTimeout(flush, 50); }
  };
  const up = ev => {
    k.removeEventListener("pointermove", move); k.removeEventListener("pointerup", up); k.removeEventListener("pointercancel", up);
    clearTimeout(timer); flush();
    if (!moved && ev.type === "pointerup") sim({ kind: "button", name: `knob${n}_push`, down: true }).then(() => sim({ kind: "button", name: `knob${n}_push`, down: false }));
  };
  k.addEventListener("pointermove", move); k.addEventListener("pointerup", up); k.addEventListener("pointercancel", up);
}
// buttons: press on pointer down, release on pointer up, so holds (ask Claude, hibernate) work like the real ones
// Shift+click latches a button down until the next click (for an ask button: the Claude app takes the focus)
const latched = new Set();
function buttonGesture(b, e) {
  const name = b.dataset.id;
  if (latched.has(name)) { latched.delete(name); b.classList.remove("down"); sim({ kind: "button", name, down: false }); return; }
  b.classList.add("down");
  if (e.shiftKey) { latched.add(name); sim({ kind: "button", name, down: true }); return; }
  const pressed = sim({ kind: "button", name, down: true });
  const up = () => {
    b.removeEventListener("pointerup", up); b.removeEventListener("pointercancel", up);
    b.classList.remove("down");
    pressed.then(() => sim({ kind: "button", name, down: false }));
  };
  b.addEventListener("pointerup", up); b.addEventListener("pointercancel", up);
}
function renderDevice() {
  dev.querySelectorAll(".ctl").forEach(b => {
    const id = b.dataset.id;
    b.setAttribute("aria-pressed", String(!playing && id === selected));
    if (b.classList.contains("cap-btn")) { b.classList.toggle("set", !!get(id)); b.classList.toggle("lit", !!live?.leds?.includes(id)); b.title = `${C[id].name}: ${legend(id) || "Not assigned"}`; }
    else b.title = `${C[id].name}: ${legend(id) || "Not assigned"}`;
  });
  dev.querySelectorAll("[data-legend]").forEach(el => {
    const t = legend(el.dataset.legend); el.textContent = t || "unassigned"; el.classList.toggle("empty", !t);
  });
  dev.querySelectorAll("[data-led]").forEach(el => el.classList.toggle("on", !!live?.knob_leds?.includes(+el.dataset.led.replace("knob", ""))));
  renderLiveDevice();
  renderBrightness();
}
// monitor brightness meter in the side column: one bar per monitor, from the bridge's DDC/CI reads
function renderBrightness() {
  const box = dev.querySelector("[data-bri]"); if (!box) return;
  const b = live?.brightness || {}, ns = (live?.monitors || []).map(m => String(m.n)).filter(n => n in b);
  const html = ns.length ? ns.map(n => `<div class="bri-col" title="Monitor ${n}: ${b[n]}%"><span class="bri-val">${b[n]}</span><span class="bri-track"><span class="bri-fill" style="height:${b[n]}%"></span></span><span class="bri-n">M${n}</span></div>`).join("")
    : `<span class="bri-none">${live ? "no DDC" : ""}</span>`;
  if (box.innerHTML !== html) box.innerHTML = html;
}
// strips whose knob is a brightness knob (strip.knob = {action:"brightness"}): monitor number and its live brightness
function knobBrightness(n) {
  const st = getStrip(n); if (st?.knob?.action !== "brightness") return null;
  const mon = st.knob.monitors?.[0] ?? +(/^monitor:(\d+)$/i.exec(st.target || "")?.[1] || 0);
  return mon ? { mon, pct: live?.brightness?.[String(mon)] ?? null } : null;
}
// live levels on the render: knob pointer = strip base, fader cap = fader position, sub line = output level and who it hits
function renderLiveDevice() {
  for (let n = 1; n <= 8; n++) {
    const lv = getStrip(n) ? live?.strips?.[n] : null;
    const knob = dev.querySelector(`[data-id="knob${n}"]`), cap = dev.querySelector(`[data-id="fader${n}"] .cap`), sub = dev.querySelector(`[data-live="${n}"]`);
    if (!knob || !cap || !sub) continue;
    const fp = dev.querySelector(`[data-fpct="${n}"]`);
    const vol = lv?.volume, fad = lv?.fader;
    // the cap sits where the physical fader is; until it moves after a bridge restart, it shows the volume instead
    const capAt = fad != null ? fad : 0;
    const kv = dev.querySelector(`[data-kval="${n}"]`);
    const ak = getStrip(n)?.knob?.action === "ask_level" ? live?.ask_keep ?? null : null;
    const bk = knobBrightness(n) || (ak != null ? { pct: Math.round(ak), title: "How much of the sound stays while you talk to Claude" } : null);
    if (bk) {
      if (kv) { kv.textContent = bk.pct != null ? bk.pct + "%" : ""; kv.classList.remove("off"); kv.title = bk.title || `Monitor ${bk.mon} brightness`; }
      knob.style.setProperty("--rot", (181 + (bk.pct ?? 0) / 100 * 358) + "deg");
    } else if (kv) {
      kv.textContent = getStrip(n) && vol != null ? pct(vol) : "";
      kv.classList.toggle("off", fad != null && vol != null && Math.abs(faderVol(fad, n) - vol) > 0.005);
      kv.title = kv.classList.contains("off") ? "Volume (knob has moved it away from the fader)" : "Volume";
    }
    if (!bk) knob.style.setProperty("--rot", (181 + (vol ?? 0) * 358) + "deg");
    if (faderDrag.has(n)) { /* the mouse has this fader */ }
    else { cap.style.setProperty("--pos", (capAt * 90) + "%");
    if (fp) {
      fp.textContent = pct(fad != null ? faderVol(fad, n) : 0);
      fp.classList.toggle("est", fad == null);
      fp.title = fad == null ? "Fader not moved since the bridge started" : `Fader at ${pct(fad)} of its travel gives ${pct(faderVol(fad, n))}`;
    } }
    const selCap = dev.querySelector(`[data-id="select${n}"]`); if (selCap) selCap.classList.toggle("wait", !!lv?.waiting);
    if (!getStrip(n)) { sub.textContent = ""; continue; }
    if (!lv) { sub.textContent = live ? "not running" : stripKind(n); continue; }
    if (lv.waiting) { sub.textContent = "waiting for a tab click"; continue; }
    sub.textContent = vol == null ? `${stripKind(n)} · idle` : stripKind(n);
    sub.title = (lv.controls || []).length ? `Controlling: ${lv.controls.join(", ")}` : "Nothing to control right now";
  }
  renderMonMaps();
}

/* ---------- editor ---------- */
const ed = document.getElementById("editor");
const TABS = {
  fader: [["strip", "Strip"], ["volume", "Fader only"], ["none", "None"]],
  knob: [["strip", "Strip"], ["volume_step", "Volume"], ["scroll", "Scroll"], ["keys", "Keys"], ["media", "Media"], ["none", "None"]],
  button: [["mute", "Mute"], ["media", "Media"], ["keys", "Keys"], ["launch", "Launch"], ["pick_tab", "Pick tab"], ["special", "Special"], ["none", "None"]]
};
function tabOf(id) {
  if (getStrip(stripN(id))) return "strip";
  const a = get(id);
  if (a && ["solo", "pause", "output_cycle", "headphones_or_mute", "status_light", "status_light_toggle", "ask_claude", "wake_toggle", "repeat_answer", "brightness", "desktop_reset"].includes(a.action)) return "special";
  return !a ? "none" : (a.action === "run" || a.action === "open") ? "launch" : a.action;
}
const APPS = ["Spotify.exe", "chrome.exe", "Discord.exe", "steam.exe", "Telegram.exe", "msedge.exe", "firefox.exe", "obs64.exe", "vlc.exe", "Teams.exe", "Zoom.exe"];
const KEY_PRESETS_BTN = [["Copy", "ctrl+c"], ["Paste", "ctrl+v"], ["Undo", "ctrl+z"], ["Screenshot", "win+shift+s"], ["Task view", "win+tab"], ["Desktop left", "ctrl+win+left"], ["Desktop right", "ctrl+win+right"], ["Show desktop", "win+d"], ["Lock PC", "win+l"], ["Mute in Discord", "ctrl+shift+m"], ["Deafen in Discord", "ctrl+shift+d"]];
const KEY_PRESETS_KNOB = [["Zoom", "ctrl+plus", "ctrl+minus"], ["Browser tabs", "ctrl+tab", "ctrl+shift+tab"], ["Undo / redo", "ctrl+y", "ctrl+z"], ["Desktops", "ctrl+win+right", "ctrl+win+left"], ["Arrow keys", "right", "left"], ["Page up / down", "pagedown", "pageup"], ["Alt-tab", "alt+tab", "alt+shift+tab"]];
function presetName(cw, ccw) { const p = KEY_PRESETS_KNOB.find(x => x[1] === cw && x[2] === ccw); return p && p[0]; }

function select(id) {
  selected = id; tab = tabOf(id);
  renderDevice(); renderEditor();
}
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

const TKINDS = [["master", "Master output"], ["mic", "Microphone input"], ["monitor", "Whatever is playing on a monitor"], ["tab", "Chrome tab picked with the Select button"], ["strip", "Whatever another strip controls"], ["app", "A specific app"], ["device", "An output device"], ["window", "Window title contains (browser tab)"], ["focused", "Focused app (window in front)"]];
function kindOf(t) {
  if (["master", "mic", "focused", "tab"].includes(t)) return t;
  if (/^strip:/i.test(t || "")) return "strip";
  const m = /^(monitor|device|window):/i.exec(t || ""); return m ? m[1].toLowerCase() : "app";
}
const monitorsList = () => live?.monitors?.length ? live.monitors : [{ n: 1 }, { n: 2 }, { n: 3 }];
function monLabel(m) {
  if (!m.w) return `Monitor ${m.n}`;
  const p = (live?.monitors || []).find(x => x.primary); let pos = "primary";
  if (!m.primary && p) pos = m.x + m.w <= p.x ? "left" : m.x >= p.x + p.w ? "right" : m.y + m.h <= p.y ? "above" : "below";
  return `Monitor ${m.n} · ${m.w}×${m.h} · ${pos}`;
}
const appList = () => [...new Set([...(live?.sessions || []).map(s => s.exe), ...APPS])];
function targetField(t, label = "Target") {
  t = t || "master"; const k = kindOf(t); let sub = "", note = "";
  if (k === "strip") {
    const n = +t.split(":")[1] || 1;
    sub = `<label class="field"><span>Strip</span><select id="tgtStrip">${[1,2,3,4,5,6,7,8].map(i => `<option value="${i}"${i === n ? " selected" : ""}>Strip ${i}${getStrip(i) ? " · " + esc(tgtLabel(getStrip(i).target)) : ""}</option>`).join("")}</select></label>`;
    note = "Follows that strip, so it always hits the same app or tab the strip's fader is moving.";
  } else if (k === "tab") {
    note = "The strip starts with no tab. Press its Select button, then click the Chrome tab you want. Needs the SMC Tab Volume extension in Chrome.";
  } else if (k === "monitor") {
    const n = +t.split(":")[1]; const ms = monitorsList();
    sub = `<label class="field"><span>Monitor</span><select id="tgtMon">${ms.map(m => `<option value="${m.n}"${m.n === n ? " selected" : ""}>${esc(monLabel(m))}</option>`).join("")}${ms.some(m => m.n === n) ? "" : `<option value="${n}" selected>Monitor ${n}</option>`}</select></label>`;
    note = "Follows what that monitor is playing: the top-most Chrome tab or app making sound there, or if nothing is playing, the tab or app showing on it. With the Chrome extension each tab is handled on its own, so Chrome windows on different monitors no longer move together.";
  } else if (k === "app") {
    sub = `<label class="field"><span>App executable</span><input type="text" class="mono" id="tgtApp" list="apps" value="${esc(t)}" placeholder="Spotify.exe"></label><datalist id="apps">${appList().map(x => `<option value="${esc(x)}">`).join("")}</datalist>`;
  } else if (k === "device") {
    const cur = t.slice(7); const devs = [...new Set([...(live?.devices || []), cur].filter(Boolean))];
    sub = `<label class="field"><span>Device</span><select id="tgtDev">${devs.map(d => `<option value="${esc(d)}"${d === cur ? " selected" : ""}>${esc(d)}</option>`).join("")}</select></label>`;
    note = "Sets that device's own volume. The device doesn't have to be the default output.";
  } else if (k === "window") {
    sub = `<label class="field"><span>Title contains</span><input type="text" id="tgtWin" value="${esc(t.slice(7))}" placeholder="YouTube"></label>`;
    note = "Follows the app that owns a window with this text in its title. For a browser that means the tab showing in that window. Windows can't set one tab's volume by itself, so this controls the whole browser.";
  }
  return `<div class="fieldrow"><label class="field"><span>${label}</span><select id="tgtKind">${TKINDS.map(([v, n]) => `<option value="${v}"${v === k ? " selected" : ""}>${n}</option>`).join("")}</select></label>${sub}</div>${note ? `<p class="hint">${note}</p>` : ""}`;
}
const defaultTarget = k => ({ master: "master", mic: "mic", focused: "focused", tab: "tab", strip: `strip:${C[selected]?.strip || 1}`, monitor: "monitor:1", app: "Spotify.exe", device: "device:" + (live?.devices?.[0] || "Speakers"), window: "window:YouTube" })[k];
function readTarget() {
  const q = s => ed.querySelector(s); const k = q("#tgtKind").value;
  if (k === "monitor") return "monitor:" + (q("#tgtMon")?.value || 1);
  if (k === "app") return q("#tgtApp")?.value.trim() || "Spotify.exe";
  if (k === "device") return "device:" + (q("#tgtDev")?.value || "");
  if (k === "window") return "window:" + (q("#tgtWin")?.value.trim() || "YouTube");
  if (k === "strip") return "strip:" + (q("#tgtStrip")?.value || 1);
  return k;
}
function recorder(fid, label, value) {
  return `<div class="field"><span>${label}</span><div class="rec">
    <input type="text" class="mono" id="${fid}" value="${esc(value || "")}" placeholder="ctrl+shift+m" spellcheck="false" autocomplete="off">
    <button type="button" class="btn" data-record="${fid}">Record</button></div></div>`;
}

function renderEditor() {
  const c = C[selected]; const a = get(selected);
  const tabs = TABS[c.kind];
  if (!tabs.some(t => t[0] === tab)) tab = tabs[0][0];
  const cur = legend(selected);
  let body = "";
  const sn = stripN(selected), strip = getStrip(sn);
  if (tab === "none") {
    body = strip
      ? `<p class="hint">${c.name} is part of strip ${sn}. Clearing it removes the whole strip, so knob ${sn} and fader ${sn} both stop doing anything.</p><div><button type="button" class="btn" id="clear">Remove strip ${sn}</button></div>`
      : `<p class="hint">${c.name} does nothing. Pick a tab above to give it a job.</p>${a ? `<div><button type="button" class="btn" id="clear">Clear ${esc(c.name)}</button></div>` : ""}`;
  } else if (tab === "strip") {
    const S = Math.round((strip.step ?? 0.01) * 100);
    body = `<p class="hint">Fader ${sn} sets the volume from 0 (bottom) to 100% (top) along the response curve below, so with Audio the lower half of the travel covers 0 to 25% for finer control at low volume. Knob ${sn} nudges that volume up or down by ${S}% per click. The next time the fader moves, the volume snaps back to the fader's position and the knob carries on from there. If another strip is aimed at the same tab or app, both strips move that one volume.</p>`
      + targetField(strip.target, "Strip controls") + `
      <div class="fieldrow">
        <label class="field"><span>Knob step per click: <b id="sstepOut">${S}%</b></span><input type="range" id="sstep" min="1" max="10" value="${S}"></label>
        <label class="field"><span>Fader response</span><select id="scurve">${CURVES.map(([v, t]) => `<option value="${v}"${curveOf(sn) == v ? " selected" : ""}>${t}</option>`).join("")}</select></label>
      </div>
      <div><button type="button" class="linkbtn" id="stepAll">Use this step and response on every strip</button></div>
      <label class="check"><input type="checkbox" id="linkMute" checked> M button ${sn} mutes whatever this strip controls</label>
      <div id="liveBox"></div>
      <div class="fieldrow"><label class="field"><span>Set the volume from here: <b id="volOut">–</b></span><input type="range" id="volSet" min="0" max="100" value="50"></label></div>
      ${strip.target === "tab" ? `<div id="tabPick"></div>` : ""}`;
  } else if (c.kind === "fader") {
    body = `<p class="hint">Fader only: the fader sets volume directly from 0 to 100% and knob ${sn} is free for other jobs.</p>` + targetField(a?.action === "volume" ? a.target : null, "Fader controls") + `
      <div class="fieldrow"><label class="field"><span>Response curve</span><select id="curve">
        ${[[1, "Linear"], [1.5, "Gentle, more room at low volume"], [2, "Audio taper"]].map(([v, n]) => `<option value="${v}"${(a?.curve ?? 1) == v ? " selected" : ""}>${n}</option>`).join("")}</select></label></div>
      <label class="check"><input type="checkbox" id="linkMute" checked> Point the M button on this strip at the same target</label>
      <p class="hint">Faders are absolute, so the volume jumps to wherever the fader sits the first time you move it after the bridge restarts.</p>`;
  } else if (tab === "volume_step") {
    const st = Math.round(((a?.action === "volume_step" && a.step) || 0.01) * 100);
    body = targetField(a?.action === "volume_step" ? a.target : null, "Knob adjusts") +
      `<div class="fieldrow"><label class="field"><span>Step per click: <b id="stepOut">${st}%</b></span><input type="range" id="step" min="1" max="10" value="${st}"></label></div>`;
  } else if (tab === "scroll") {
    const s = a?.action === "scroll" ? a : { axis: "v", amount: 1 };
    body = `<div class="chips" role="group" aria-label="Direction">
        <button type="button" class="chip" data-axis="v" aria-pressed="${s.axis !== "h"}">Vertical</button>
        <button type="button" class="chip" data-axis="h" aria-pressed="${s.axis === "h"}">Horizontal</button></div>
      <div class="fieldrow"><label class="field"><span>Lines per click: <b id="amtOut">${s.amount || 1}</b></span><input type="range" id="amount" min="1" max="6" value="${s.amount || 1}"></label>
      <label class="check"><input type="checkbox" id="invert"${s.invert ? " checked" : ""}> Reverse direction</label></div>`;
  } else if (tab === "keys" && c.kind === "knob") {
    const k = a?.action === "keys" ? a : {};
    body = `<div class="chips">${KEY_PRESETS_KNOB.map(([n, cw, ccw]) => `<button type="button" class="chip" data-kp="${cw}|${ccw}" aria-pressed="${k.cw === cw && k.ccw === ccw}">${n}</button>`).join("")}</div>
      <div class="fieldrow">${recorder("cw", "Turn right sends", k.cw)}${recorder("ccw", "Turn left sends", k.ccw)}</div>
      <p class="hint">Click Record and press the combo. Windows grabs some Win-key shortcuts before the browser sees them, so type those as text, for example ctrl+win+left.</p>`;
  } else if (tab === "keys") {
    const k = a?.action === "keys" ? a.keys : "";
    body = `<div class="chips">${KEY_PRESETS_BTN.map(([n, v]) => `<button type="button" class="chip" data-bp="${v}" aria-pressed="${k === v}">${n}<kbd>${prettyKeys(v)}</kbd></button>`).join("")}</div>
      <div class="fieldrow">${recorder("keys", "Shortcut", k)}</div>
      <p class="hint">Click Record and press the combo. Windows grabs some Win-key shortcuts before the browser sees them, so type those as text, for example win+shift+s.</p>`;
  } else if (tab === "media" && c.kind === "knob") {
    const m = a?.action === "media" ? a : { cw: "next", ccw: "previous" };
    const keys = mediaKeys(m.app);
    const opt = v => keys.map(([k, n]) => `<option value="${k}"${v === k ? " selected" : ""}>${n}</option>`).join("");
    body = mediaAppField(m.app) + `<div class="fieldrow"><label class="field"><span>Turn right</span><select id="mcw">${opt(m.cw)}</select></label>
      <label class="field"><span>Turn left</span><select id="mccw">${opt(m.ccw)}</select></label></div>`;
  } else if (tab === "media") {
    const cur = a?.action === "media" ? a.key : null, app = a?.action === "media" ? a.app : "";
    body = mediaAppField(app) + `<div class="chips">${mediaKeys(app).map(([k, n]) => `<button type="button" class="chip" data-media="${k}" aria-pressed="${cur === k}">${n}</button>`).join("")}</div>`
      + (app ? `<p class="hint">Goes straight to ${esc(appShort(app))}'s player controls, even while something else is playing. A play / pause button lights up while ${esc(appShort(app))} is playing.</p>` : `<p class="hint">Sends a normal media key, so Windows decides which player gets it, usually whichever played last.</p>`);
  } else if (tab === "mute") {
    body = targetField(a?.action === "mute" ? a.target : null, "Button mutes") +
      `<p class="hint">Press once to mute, again to unmute. The button light follows the real mute state, even if you mute from Windows.</p>`;
  } else if (tab === "special") {
    const act = a?.action === "brightness" ? (a.step < 0 ? "brightness-" : "brightness+") : (a?.action || "solo"), n = a?.strip || c.strip || 1;
    const SP = [["solo", "Solo a strip"], ["pause", "Pause / play a strip"], ["output_cycle", "Switch audio output"], ["headphones_or_mute", "Headphones, or mute when they're off"], ["status_light", "Claude status light"], ["status_light_toggle", "Turn the Claude light feature on/off"], ["ask_claude", "Ask Claude out loud (hold)"], ["wake_toggle", "Turn \"Hey Claude\" on/off"], ["repeat_answer", "Repeat / stop the spoken answer"], ["brightness+", "Monitor brightness up"], ["brightness-", "Monitor brightness down"], ["desktop_reset", "Reset desktop"]];
    const HINT = {
      solo: "Mutes every other strip so you only hear this one; press again to bring them back. Several strips can be soloed at once. Master and output devices are never muted. Your own M-button mutes are left alone.",
      pause: "Pauses whatever the strip is playing right now (a tab, Spotify, or any app with Windows media controls) and lights up. Press again to resume exactly what it paused.",
      output_cycle: "Switches Windows to the next output device in the list below each press. The light then blinks to tell you which one: headphones once, the next device 3 times, then 5, 7 and so on, in the order of the list.",
      headphones_or_mute: "Headphones connected: switches to them, and stays on them if they're already playing. Headphones off: mutes and unmutes what this strip controls instead. The light stays on for 2 s after switching to the headphones, and blinks for 4 s when they aren't connected.",
      status_light: "Blinks while Claude is waiting on you and stays lit when it has finished a response. Press it to turn it off.",
      status_light_toggle: "Switches the Claude status light feature on or off. Lit while the feature is on. While it's off, the status light stays dark whatever Claude does.",
      wake_toggle: "Switches listening for \"Hey Claude\" on or off, and with it the few seconds it listens after a spoken answer. It says which one out loud, and the button lights up once for on, three times for off.",
      repeat_answer: "Reads Claude's last spoken answer out loud again. Press it while an answer is playing to stop it. Two blinks: there's nothing to repeat yet.",
      ask_claude: "Right after letting go, tap the button again to cancel the question, or hold it again to add more. Hold the button, ask your question, let go to send it. It uses the app's own dictation. The light blinks while Claude opens, stays on while it's listening (start talking then), and blinks again while it sends. Speakers are muted (or turned down, if you pick that) only while the light is solid; headphones just get quieter. If Claude never turned the microphone on, nothing is sent.",
      "brightness+": "Raises the brightness of every monitor by 10% each press (over DDC/CI, so it changes the monitor's own backlight setting).",
      desktop_reset: "Double press to reset virtual desktop 1. The button lights after the first press.",
      "brightness-": "Lowers the brightness of every monitor by 10% each press (over DDC/CI, so it changes the monitor's own backlight setting)."
    };
    body = `<div class="fieldrow"><label class="field"><span>Action</span><select id="spAction">${SP.map(([v, t]) => `<option value="${v}"${v === act ? " selected" : ""}>${t}</option>`).join("")}</select></label>
      ${act === "solo" || act === "pause" ? `<label class="field"><span>Strip</span><select id="spStrip">${[1,2,3,4,5,6,7,8].map(i => `<option value="${i}"${i === n ? " selected" : ""}>Strip ${i}${getStrip(i) ? " · " + esc(stripName(i)) : ""}</option>`).join("")}</select></label>` : ""}</div>
      <p class="hint">${HINT[act]}</p>
      ${act === "ask_claude" ? `<div class="fieldrow"><label class="field"><span>Ask in</span><select id="askApp">${[["same", "Always the same chat"], ["chat", "A new chat every time"], ["code", "A new Claude Code session"], ["current", "Whatever is open in Claude"]].map(([v, t]) => `<option value="${v}"${v === (a?.app || "same") ? " selected" : ""}>${t}</option>`).join("")}</select></label>
        <label class="field"><span>Claude answers</span><select id="askSpeak"><option value="0"${askAll(a).speak ? "" : " selected"}>In the chat</option><option value="1"${askAll(a).speak ? " selected" : ""}>In the chat and out loud</option></select></label>
        <label class="field"><span>While it listens</span><select id="askQuiet">${[["1", "Mute the speakers"], [String(askAll(a).speaker_volume || 20), `Turn the speakers down to ${askAll(a).speaker_volume || 20}%`], ["0", "Leave the sound on"]].map(([v, t]) => `<option value="${v}"${v === (askAll(a).mute_speakers === false ? "0" : String(askAll(a).speaker_volume || 1)) ? " selected" : ""}>${t}</option>`).join("")}</select></label></div>
        <p class="hint">"Ask in" is only for this button. The other two count for every ask button and for "hey Claude", like everything in the Voice tab.</p>
        ${(a?.app || "same") === "same" ? `<p class="hint">${live?.ask_chat ? `Questions go to "${esc(live.ask_chat.title || live.ask_chat.id)}".` : "The next question starts a new chat, and later ones stay in it."} ${live?.ask_chat ? `<button type="button" class="chip" id="askNew">Start a new chat next time</button>` : ""}</p>` : ""}` : ""}
      ${act === "output_cycle" ? outputPicker(a) : ""}`;
  } else if (tab === "pick_tab") {
    const n = a?.strip || c.strip || 5, st = getStrip(n);
    body = `<div class="fieldrow"><label class="field"><span>Picks the tab for</span><select id="pickStrip">${[1,2,3,4,5,6,7,8].map(i => `<option value="${i}"${i === n ? " selected" : ""}>Strip ${i}${getStrip(i) ? " · " + esc(tgtLabel(getStrip(i).target)) : " (not set up)"}</option>`).join("")}</select></label></div>
      <p class="hint">Press once: the strip lets go of its tab, the button lights up, and the next Chrome tab you click or switch to becomes the strip's tab (the light goes off). Press again while it's lit to cancel, leaving the strip connected to nothing. Works on Chrome tabs only.</p>
      ${st && st.target !== "tab" ? `<p class="hint">Strip ${n} normally controls ${esc(tgtLabel(st.target))}. A picked tab takes over until you cancel with a double press.</p>` : ""}
      ${!st ? `<p class="hint">Strip ${n} isn't set up yet. Click its fader and choose Strip, with target "Chrome tab picked with the Select button".</p>` : ""}`;
  } else if (tab === "launch") {
    const isOpen = a?.action === "open";
    body = `<div class="chips" role="group" aria-label="Launch type">
        <button type="button" class="chip" data-launch="run" aria-pressed="${!isOpen}">Run a command</button>
        <button type="button" class="chip" data-launch="open" aria-pressed="${isOpen}">Open a file or folder</button></div>
      <div class="fieldrow"><label class="field" style="flex:1"><span>${isOpen ? "Path" : "Command"}</span>
        <input type="text" class="mono" id="launchVal" style="width:100%;max-width:560px" value="${esc(isOpen ? a?.path : a?.action === "run" ? a.cmd : "")}" placeholder="${isOpen ? "C:\\path\\to\\folder" : "start spotify:"}"></label></div>
      <p class="hint">Commands run through the Windows shell on your PC, so anything that works in a Run box works here.</p>`;
  }
  ed.innerHTML = `
    <div class="ed-head"><h2>${esc(c.name)}</h2><span class="meta">${esc(c.midi)}</span>
      <span class="tag${c.seen ? " seen" : ""}">${c.seen ? "Seen on your unit" : "From Mackie spec"}</span>
      <span class="cur">Now: <b>${esc(cur || "Not assigned")}</b></span></div>
    <div class="tabs" role="tablist">${tabs.map(([k, n]) => `<button type="button" role="tab" data-tab="${k}" aria-selected="${k === tab}">${n}</button>`).join("")}</div>
    <div class="ed-body">${body}</div>`;
  wireEditor();
  renderLiveEditor();
  renderLiveExtras();
}
// checkboxes for which output devices the output_cycle button rotates through (devices = name parts, none = all)
function outputPicker(a) {
  const parts = Array.isArray(a?.devices) ? a.devices.map(String) : [], devs = live?.devices || [];
  if (!devs.length && !parts.length) return `<p class="hint">The output devices show here when the page is connected to your PC.</p>`;
  const hit = (d, p) => d.toLowerCase().includes(p.toLowerCase());
  const gone = parts.filter(p => !devs.some(d => hit(d, p)));
  const row = (name, on, isGone) => `<label class="check"><input type="checkbox" data-outdev="${esc(name)}"${isGone ? ' data-gone="1"' : ""}${on ? " checked" : ""}> ${esc(name)}${isGone ? " (not connected now)" : ""}${name === live?.output ? " <b>(now)</b>" : ""}</label>`;
  return `<div class="fieldrow" style="flex-direction:column;align-items:flex-start;gap:6px"><span>Rotate through</span>
      ${devs.map(d => row(d, !parts.length || parts.some(p => hit(d, p)), false)).join("")}${gone.map(p => row(p, true, true)).join("")}</div>
    <p class="hint">${parts.length ? "Only the ticked devices are used. A ticked device that isn't connected is skipped until it is." : "All connected devices are used. Untick the ones you want the button to skip."}</p>`;
}
// swing graphic + numbers for the selected strip, refreshed by live polling without rebuilding the form
function renderLiveEditor() {
  const box = ed.querySelector("#liveBox"); if (!box) return;
  const n = stripN(selected), s = getStrip(n); if (!s) return;
  const lv = live?.strips?.[n];
  if (!lv || lv.target !== s.target) {
    box.innerHTML = `<p class="hint">${live ? "Waiting for the bridge to pick up this change." : "Live levels for this strip show here when the page is connected to your PC."}</p>`;
    return;
  }
  if (lv.waiting) { box.innerHTML = `<p class="readout">Waiting for you to click a Chrome tab. Press Select ${n} again to cancel.</p>`; return; }
  if (s.target === "tab" && !lv.picked) { box.innerHTML = `<p class="readout">No tab picked. Press Select ${n} on the mixer, then click the tab you want.</p>`; return; }
  if (lv.volume == null) { box.innerHTML = `<p class="readout">Nothing to control right now.</p>`; return; }
  const out = lv.volume, f = lv.fader;
  const who = (lv.controls || []).map(x => x.replace(/\.exe$/i, "")).join(", ") || "nothing right now";
  box.innerHTML = `<div class="swing" aria-hidden="true"><div class="rail"></div>
      <div class="win" style="left:0;width:${out * 100}%"></div>
      ${f != null ? `<div class="mk" style="left:${faderVol(f, n) * 100}%" title="Fader"></div>` : ""}<div class="now" style="left:${out * 100}%"></div>
      <div class="ticks"><span>0</span><span>50</span><span>100</span></div></div>
    <div class="readout">Volume <b>${pct(out)}</b> · Fader <b>${f == null ? "not moved since the bridge started" : `${pct(f)} of travel → ${pct(faderVol(f, n))}`}</b>${f != null && Math.abs(faderVol(f, n) - out) > 0.005 ? ` · Knob offset <b>${out > faderVol(f, n) ? "+" : "−"}${Math.round(Math.abs(out - faderVol(f, n)) * 100)}%</b>` : ""} · Controlling <b>${esc(who)}</b></div>`;
}

function wireEditor() {
  const c = C[selected]; const a = get(selected); const q = s => ed.querySelector(s);
  ed.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => {
    tab = b.dataset.tab;
    if (tab === "none") { renderEditor(); return; }
    if (tab === "strip") {
      const n = stripN(selected);
      if (!getStrip(n)) {
        const t = get(`fader${n}`)?.target || get(`knob${n}`)?.target || "master";
        setStrip(n, { target: t, step: 0.01 });
      }
      renderEditor(); return;
    }
    // switching tab assigns a sensible default right away, like Launcher does
    if (tabOf(selected) !== tab) {
      const d = {
        volume: { action: "volume", target: "master" }, volume_step: { action: "volume_step", target: "master", step: 0.01 },
        scroll: { action: "scroll", axis: "v", amount: 1 },
        keys: c.kind === "knob" ? { action: "keys", cw: "ctrl+plus", ccw: "ctrl+minus" } : { action: "keys", keys: "ctrl+c" },
        media: c.kind === "knob" ? { action: "media", cw: "next", ccw: "previous" } : { action: "media", key: "play_pause" },
        mute: { action: "mute", target: c.strip ? `strip:${c.strip}` : "master" }, launch: { action: "run", cmd: "" },
        pick_tab: { action: "pick_tab", strip: c.strip || 5 },
        special: { action: "solo", strip: c.strip || 1 }
      }[tab];
      if (d) setAction(selected, d);
    }
    renderEditor();
  });
  const clr = q("#clear"); if (clr) clr.onclick = () => { setAction(selected, null); renderEditor(); };
  if (q("#spAction")) {
    const save = () => {
      const act = q("#spAction").value, n = q("#spStrip") ? +q("#spStrip").value : (c.strip || 1);
      const prev = get(selected), same = prev?.action === (act.startsWith("brightness") ? "brightness" : act);
      setAction(selected, act === "solo" || act === "pause" ? { action: act, strip: n }
        : act.startsWith("brightness") ? { ...(same ? prev : {}), action: "brightness", step: (act.endsWith("-") ? -1 : 1) * (same ? Math.abs(prev.step) || 10 : 10) }
        : same ? { ...prev } : { action: act });          // same action picked again: keep its settings (desktop, force_after, devices)
      renderEditor();
    };
    if (q("#askApp")) q("#askApp").onchange = () => { setAction(selected, { ...get(selected), action: "ask_claude", app: q("#askApp").value }); renderEditor(); };
    if (q("#askNew")) q("#askNew").onclick = async () => { await api("/api/ask/new", { method: "POST", body: "{}" }); if (live) live.ask_chat = null; renderEditor(); };
    if (q("#askSpeak")) q("#askSpeak").onchange = () => { setAsk({ speak: q("#askSpeak").value === "1" || undefined }); renderEditor(); };
    if (q("#askQuiet")) q("#askQuiet").onchange = () => { const v = q("#askQuiet").value; setAsk({ mute_speakers: v === "0" ? false : undefined, speaker_volume: +v > 1 ? +v : undefined }); renderEditor(); };
    q("#spAction").onchange = save; if (q("#spStrip")) q("#spStrip").onchange = save;
  }
  ed.querySelectorAll("[data-outdev]").forEach(cb => cb.onchange = () => {
    const all = [...ed.querySelectorAll("[data-outdev]")], on = all.filter(x => x.checked).map(x => x.dataset.outdev);
    const { devices, ...rest } = get(selected) || { action: "output_cycle" };
    // every connected device ticked (and nothing extra remembered) or nothing ticked: cycle through all of them
    const everything = !on.length || (all.every(x => x.checked || x.dataset.gone) && on.every(d => (live?.devices || []).includes(d)));
    setAction(selected, everything ? rest : { ...rest, devices: on });
    renderEditor();
  });
  if (q("#pickStrip")) q("#pickStrip").onchange = () => { setAction(selected, { action: "pick_tab", strip: +q("#pickStrip").value }); renderEditor(); };

  const tk = q("#tgtKind");
  if (tk) {
    const linkMute = (n, t) => {
      if (!q("#linkMute")?.checked) return;
      const m = get(`mute${n}`);
      if (!m || m.action === "mute") setAction(`mute${n}`, { action: "mute", target: tab === "strip" ? `strip:${n}` : t });
      if (tab === "strip" && t === "tab" && !get(`select${n}`)) setAction(`select${n}`, { action: "pick_tab", strip: n });
    };
    const apply = t => {
      const sn = stripN(selected);
      if (tab === "strip") { setStrip(sn, { ...getStrip(sn), target: t }); linkMute(sn, t); renderLiveEditor(); }
      else if (c.kind === "fader") {
        const cv = Number(q("#curve").value);
        setAction(selected, { action: "volume", target: t, curve: cv === 1 ? undefined : cv }); linkMute(c.strip, t);
      } else if (tab === "volume_step") setAction(selected, { action: "volume_step", target: t, step: Number(q("#step").value) / 100 });
      else if (tab === "mute") setAction(selected, { action: "mute", target: t });
      updateCur();
    };
    tk.onchange = () => { apply(defaultTarget(tk.value)); renderEditor(); };
    ["#tgtMon", "#tgtDev", "#tgtStrip"].forEach(s => { if (q(s)) q(s).onchange = () => apply(readTarget()); });
    ["#tgtApp", "#tgtWin"].forEach(s => { if (q(s)) q(s).oninput = () => apply(readTarget()); });
    if (q("#curve")) q("#curve").onchange = () => apply(readTarget());
    if (q("#step")) q("#step").oninput = () => { q("#stepOut").textContent = q("#step").value + "%"; apply(readTarget()); };
  }
  if (q("#sstep")) {
    const sn = stripN(selected);
    q("#sstep").oninput = () => {
      const S = +q("#sstep").value; q("#sstepOut").textContent = `${S}%`;
      const { range, ...rest } = getStrip(sn); setStrip(sn, { ...rest, step: S / 100 }); updateCur();
    };
    q("#scurve").onchange = () => {
      const { range, ...rest } = getStrip(sn); setStrip(sn, { ...rest, curve: +q("#scurve").value }); renderDevice(); renderLiveEditor();
    };
    q("#stepAll").onclick = () => {
      const S = +q("#sstep").value / 100; let k = 0;
      for (let n = 1; n <= 8; n++) { const s = getStrip(n); if (s) { const { range, ...rest } = s; cfg.strips[`strip${n}`] = { ...rest, step: S, curve: +q("#scurve").value }; k++; } }
      changed(); toast(`Knob step ${Math.round(S * 100)}% and the selected response set on ${k} strips`);
    };
  }
  ed.querySelectorAll("[data-axis]").forEach(b => b.onclick = () => { setAction(selected, { ...get(selected), action: "scroll", axis: b.dataset.axis }); renderEditor(); });
  if (q("#amount")) {
    const ap = () => { q("#amtOut").textContent = q("#amount").value; setAction(selected, { action: "scroll", axis: get(selected)?.axis || "v", amount: Number(q("#amount").value), invert: q("#invert").checked || undefined }); updateCur(); };
    q("#amount").oninput = ap; q("#invert").onchange = ap;
  }
  ed.querySelectorAll("[data-kp]").forEach(b => b.onclick = () => { const [cw, ccw] = b.dataset.kp.split("|"); setAction(selected, { action: "keys", cw, ccw }); renderEditor(); });
  ed.querySelectorAll("[data-bp]").forEach(b => b.onclick = () => { setAction(selected, { action: "keys", keys: b.dataset.bp }); renderEditor(); });
  const curApp = () => { const s = q("#mediaApp"); if (!s) return undefined; return (s.value === "__other" ? q("#mediaAppOther").value.trim() : s.value) || undefined; };
  ed.querySelectorAll("[data-media]").forEach(b => b.onclick = () => { setAction(selected, { action: "media", key: b.dataset.media, app: curApp() }); renderEditor(); });
  if (q("#mcw")) { const ap = () => { setAction(selected, { action: "media", cw: q("#mcw").value, ccw: q("#mccw").value, app: curApp() }); updateCur(); }; q("#mcw").onchange = ap; q("#mccw").onchange = ap; }
  if (q("#mediaApp")) {
    const keep = () => {
      const cur = get(selected) || {}, app = curApp(), ok = mediaKeys(app).map(x => x[0]);
      const fix = k => ok.includes(k) ? k : "play_pause";
      setAction(selected, c.kind === "knob"
        ? { action: "media", cw: ok.includes(cur.cw) ? cur.cw : "next", ccw: ok.includes(cur.ccw) ? cur.ccw : "previous", app }
        : { action: "media", key: fix(cur.key), app });
    };
    q("#mediaApp").onchange = () => {
      q("#mediaAppOtherWrap").hidden = q("#mediaApp").value !== "__other";
      if (q("#mediaApp").value === "__other") { q("#mediaAppOther").focus(); return; }
      keep(); renderEditor();
    };
    q("#mediaAppOther").oninput = () => { keep(); updateCur(); };
  }
  ed.querySelectorAll("[data-launch]").forEach(b => b.onclick = () => {
    const v = q("#launchVal").value.trim();
    setAction(selected, b.dataset.launch === "open" ? { action: "open", path: v } : { action: "run", cmd: v }); renderEditor();
  });
  if (q("#launchVal")) q("#launchVal").oninput = e => {
    const isOpen = get(selected)?.action === "open"; const v = e.target.value;
    setAction(selected, isOpen ? { action: "open", path: v } : { action: "run", cmd: v }); updateCur();
  };
  // key fields
  const keyField = fid => {
    const inp = q("#" + fid); if (!inp) return;
    const commit = () => {
      const v = inp.value.trim().toLowerCase().replace(/\s+/g, "");
      if (fid === "keys") setAction(selected, { action: "keys", keys: v });
      else setAction(selected, { action: "keys", cw: q("#cw").value.trim().toLowerCase(), ccw: q("#ccw").value.trim().toLowerCase() });
      updateCur();
      ed.querySelectorAll("[data-bp],[data-kp]").forEach(b => b.setAttribute("aria-pressed", "false"));
    };
    inp.oninput = commit;
    inp.onkeydown = e => {
      if (inp.dataset.recording !== "true") return;
      e.preventDefault();
      const combo = comboFrom(e);
      if (combo) { inp.value = combo; if (!/^(ctrl|shift|alt|win)$/.test(combo.split("+").pop())) { stopRec(inp); commit(); } else inp.value = combo + "+"; }
    };
    inp.onblur = () => stopRec(inp);
  };
  ["keys", "cw", "ccw"].forEach(keyField);
  ed.querySelectorAll("[data-record]").forEach(b => b.onclick = () => {
    const inp = q("#" + b.dataset.record);
    inp.dataset.recording = "true"; inp.value = ""; inp.placeholder = "Press keys now"; b.textContent = "Listening"; inp.focus();
  });
}
function stopRec(inp) {
  if (inp.dataset.recording !== "true") return;
  inp.dataset.recording = "false"; inp.placeholder = "ctrl+shift+m";
  const b = ed.querySelector(`[data-record="${inp.id}"]`); if (b) b.textContent = "Record";
  if (inp.value.endsWith("+")) inp.value = inp.value.slice(0, -1);
}
const CODE_MAP = { Equal: "plus", NumpadAdd: "plus", Minus: "minus", NumpadSubtract: "minus", Space: "space", Tab: "tab", Enter: "enter", NumpadEnter: "enter", Escape: "esc", Backspace: "backspace", Delete: "delete", Home: "home", End: "end", PageUp: "pageup", PageDown: "pagedown", ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down", PrintScreen: "printscreen", BracketLeft: "[", BracketRight: "]", Semicolon: ";", Quote: "'", Comma: ",", Period: ".", Slash: "/", Backslash: "\\", Backquote: "`" };
function comboFrom(e) {
  const mods = []; if (e.ctrlKey) mods.push("ctrl"); if (e.shiftKey) mods.push("shift"); if (e.altKey) mods.push("alt"); if (e.metaKey) mods.push("win");
  let k = null; const code = e.code || "";
  if (/^Key[A-Z]$/.test(code)) k = code.slice(3).toLowerCase();
  else if (/^Digit\d$/.test(code)) k = code.slice(5);
  else if (/^Numpad\d$/.test(code)) k = code.slice(6);
  else if (/^F\d{1,2}$/.test(code)) k = code.toLowerCase();
  else if (CODE_MAP[code]) k = CODE_MAP[code];
  else if (!["Control", "Shift", "Alt", "Meta"].includes(e.key)) k = (e.key || "").toLowerCase();
  return k ? [...mods, k].join("+") : mods.join("+");
}
function updateCur() { const b = ed.querySelector(".cur b"); if (b) b.textContent = legend(selected) || "Not assigned"; }

/* ---------- config view, dirty state ---------- */
function renderToml() { document.getElementById("toml").textContent = serialize(cfg); }
function renderDirty() {
  const d = savedText !== null && serialize(cfg) !== savedText;
  document.getElementById("dirty").hidden = !d;
}
document.getElementById("btnCopy").onclick = async () => {
  const t = serialize(cfg);
  try { await navigator.clipboard.writeText(t); toast("TOML copied"); }
  catch { const r = document.createRange(); r.selectNodeContents(document.getElementById("toml")); const s = getSelection(); s.removeAllRanges(); s.addRange(r); toast("Text selected. Press Ctrl+C to copy."); }
};
document.getElementById("btnDownload").onclick = () => {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([serialize(cfg)], { type: "text/plain" }));
  a.download = "smc_config.toml"; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
};
const resetConfirm = document.getElementById("resetConfirm");
document.getElementById("btnReset").onclick = () => { resetConfirm.hidden = false; };
document.getElementById("btnResetNo").onclick = () => { resetConfirm.hidden = true; };
document.getElementById("btnResetYes").onclick = () => {
  // connection settings and the monitor order aren't mappings, so they stay
  const keep = Object.fromEntries(Object.entries(cfg).filter(([k]) => k === "device" || !KNOWN_SECTIONS.includes(k)));
  cfg = { ...parseToml(DEFAULT_TOML).data, ...keep };
  resetConfirm.hidden = true; changed(); renderEditor(); toast("Default layout restored. Save to PC to apply it.");
};

/* ---------- nav ---------- */
const TITLES = { mapping: "Mapping", voice: "Voice", config: "Config file", connection: "Connection" };
document.querySelectorAll("[data-view]").forEach(b => b.onclick = () => {
  const v = b.dataset.view;
  document.querySelectorAll("[data-view]").forEach(x => x.setAttribute("aria-current", String(x === b)));
  for (const k of Object.keys(TITLES)) document.getElementById("view-" + k).hidden = k !== v;
  document.getElementById("viewTitle").textContent = TITLES[v];
  currentView = v;
  document.dispatchEvent(new CustomEvent("smc-view", { detail: v }));
});

/* ---------- connection settings ---------- */
const portIn = document.getElementById("portMatch");
document.getElementById("connAddr").textContent = location.origin;
portIn.oninput = () => { (cfg.device ||= {}).port_match = portIn.value.trim() || "SMC-Mixer"; changed(); };

/* ---------- status + toast ---------- */
let toastT;
function toast(msg) { const t = document.getElementById("toast"); t.textContent = msg; t.hidden = false; clearTimeout(toastT); toastT = setTimeout(() => t.hidden = true, 3600); }
function status(s, text, connText) {
  const p = document.getElementById("status"); p.dataset.s = s; document.getElementById("statusText").textContent = text;
  document.getElementById("connStatus").textContent = connText || text;
}
function banner(msg, kind = "") {
  const b = document.getElementById("banner");
  if (!msg) { b.hidden = true; return; }
  b.className = "banner " + kind; b.textContent = msg; b.hidden = false;
}
const nowStr = () => new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });

/* ---------- talking to the bridge (this page is served by it) ---------- */
const btnLoad = document.getElementById("btnLoad"), btnSave = document.getElementById("btnSave");
async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", "X-SMC": "1", ...(opts.headers || {}) } });
  let j = null; try { j = await r.json(); } catch {}
  if (!r.ok || (j && j.ok === false)) throw new Error((j && j.error) || `HTTP ${r.status}`);
  return j;
}
let loading = false;
async function loadFromPC() {
  if (loading) return; loading = true;
  btnLoad.disabled = true; status("busy", "Loading");
  try {
    const { text, path } = await api("/api/config");
    const { data, problems } = parseToml(text);
    cfg = { ...data, device: data.device || { port_match: "SMC-Mixer" }, strips: data.strips || {}, faders: data.faders || {}, knobs: data.knobs || {}, buttons: data.buttons || {} };
    savedText = serialize(cfg); conn = "ok";
    portIn.value = cfg.device.port_match || "SMC-Mixer";
    renderConnMode();
    document.getElementById("connLoaded").textContent = nowStr();
    document.getElementById("connPath").textContent = path;
    status("ok", "Connected", "Connected to the bridge.");
    banner(problems.length ? `Loaded, but skipped ${problems.length} line(s) it couldn't read: ${problems.slice(0, 3).join("; ")}` : "", problems.length ? "bad" : "");
    suppressSave = true; changed(); suppressSave = false;
    renderEditor();
    document.dispatchEvent(new CustomEvent("smc-config"));
  } catch (e) {
    conn = "offline";
    status("bad", "Bridge not running", `Can't reach the bridge: ${e.message}`);
    banner("Can't reach the bridge. It starts with Windows; if it isn't running, double-click start_bridge.cmd in the smc-mixer folder, or check smc_bridge.log.", "bad");
  } finally { btnLoad.disabled = false; loading = false; }
}
let saveTimer = null, suppressSave = false;
function scheduleSave() {
  if (suppressSave || !autosave || conn !== "ok") return;
  clearTimeout(saveTimer); saveTimer = setTimeout(() => saveToPC(true), 400);
}
async function saveToPC(quiet) {
  if (conn !== "ok") { toast("The bridge isn't reachable, so nothing was saved."); return; }
  const text = serialize(cfg);
  if (quiet && text === savedText) return;
  btnSave.disabled = true; status("busy", "Saving");
  try {
    await api("/api/config", { method: "PUT", body: JSON.stringify({ text }) });
    savedText = text;
    document.getElementById("connSaved").textContent = nowStr();
    status("ok", "Saved", "Connected. Last save went through.");
    banner(""); renderDirty();
    if (!quiet) toast("Saved. The bridge is using it now.");
  } catch (e) {
    status("bad", "Save failed", e.message);
    banner(`Not saved: ${e.message}`, "bad");
  } finally { btnSave.disabled = false; }
}
// the bridge pushes live status; the page reloads itself when the UI files change
function startLive() {
  let es;
  try { es = new EventSource("/api/events"); } catch { return; }
  es.addEventListener("status", ev => {
    let data; try { data = JSON.parse(ev.data); } catch { return; }
    const fresh = !live || JSON.stringify([data.strips, data.leds, data.knob_leds, data.soloed, data.paused, data.light, data.output, data.light_enabled, data.wake_enabled, data.ask_keep]) !== JSON.stringify([live.strips, live.leds, live.knob_leds, live.soloed, live.paused, live.light, live.output, live.light_enabled, live.wake_enabled, live.ask_keep]);
    const other = JSON.stringify([data.monitors, data.sessions, data.chrome]) !== JSON.stringify([live?.monitors, live?.sessions, live?.chrome]);
    live = data;
    if (conn !== "ok") loadFromPC();
    if (fresh) { renderDevice(); renderLiveEditor(); updateCur(); }
    else if (other) renderMonMaps();
    if (fresh || other) renderLiveExtras();
    renderConnLive();
    renderBattery();
    renderConnMode();
    renderOutput();
    renderWake();
    renderBrightness();
    document.dispatchEvent(new CustomEvent("smc-live"));
  });
  es.addEventListener("reload", () => {
    try { sessionStorage.setItem("smc-ui", JSON.stringify({ selected, view: currentView })); } catch {}
    location.reload();
  });
  es.onerror = () => { if (conn === "ok") { conn = "lost"; status("warn", "Reconnecting", "Lost the bridge, retrying."); } };
}
// tab picker + "set volume" slider inside the strip editor
function renderLiveExtras() {
  const n = stripN(selected), s = getStrip(n), lv = live?.strips?.[n];
  const vs = ed.querySelector("#volSet");
  if (vs && document.activeElement !== vs && lv?.volume != null) { vs.value = Math.round(lv.volume * 100); ed.querySelector("#volOut").textContent = pct(lv.volume); }
  const tp = ed.querySelector("#tabPick"); if (!tp || !s) return;
  const ch = live?.chrome;
  if (!ch?.connected) { tp.innerHTML = `<p class="hint">The Chrome extension isn't connected, so there are no tabs to pick.</p>`; return; }
  const tabs = (ch.tabs || []).slice().sort((a, b) => (b.audible - a.audible) || (b.active - a.active));
  tp.innerHTML = `<div class="field"><span>Chrome tab for strip ${n}</span>
    <div class="chips"><button type="button" class="chip" data-pickmode="wait" aria-pressed="${!!lv?.waiting}">Wait for my next tab click</button>
    <button type="button" class="chip" data-pickmode="clear">Disconnect</button></div>
    <div class="tablist">${tabs.map(t => `<button type="button" class="chip" data-pick="${t.id}" aria-pressed="${lv?.picked === t.title}" title="${esc(t.title)}">${t.audible ? "♪ " : ""}${esc(t.title || "Untitled")}${(ch.browsers || []).length > 1 && t.browser ? ` · ${esc(t.browser)}` : ""}${t.monitor ? ` · monitor ${t.monitor}` : ""}</button>`).join("") || `<p class="hint">No playing or open tabs reported yet.</p>`}</div></div>`;
}
ed.addEventListener("click", async e => {
  const b = e.target.closest("[data-pick],[data-pickmode]"); if (!b) return;
  const n = stripN(selected);
  try {
    await api("/api/pick", { method: "POST", body: JSON.stringify(b.dataset.pick ? { strip: n, tab_id: b.dataset.pick } : { strip: n, mode: b.dataset.pickmode }) });
  } catch (err) { toast(err.message); }
});
let volTimer = null;
ed.addEventListener("input", e => {
  if (e.target.id !== "volSet") return;
  const v = +e.target.value / 100; ed.querySelector("#volOut").textContent = pct(v);
  clearTimeout(volTimer);
  volTimer = setTimeout(() => api("/api/volume", { method: "POST", body: JSON.stringify({ strip: stripN(selected), volume: v }) }).catch(err => toast(err.message)), 60);
});


// "Hey Claude" switch, applied straight away
const wakeEl = document.getElementById("wakeSwitch");
function renderWake() {
  wakeEl.hidden = !live || live.wake_enabled == null;
  wakeEl.setAttribute("aria-checked", String(!!live?.wake_enabled));
}
wakeEl.addEventListener("click", async () => {
  const on = wakeEl.getAttribute("aria-checked") !== "true";
  wakeEl.setAttribute("aria-checked", String(on));
  try { await api("/api/wake", { method: "POST", body: JSON.stringify({ enabled: on }) }); }
  catch (err) { renderWake(); toast(err.message); }
});

// Auto / USB / Bluetooth switch. Applied straight away through /api/config/patch (even with auto-save off);
// the green dot marks the link actually in use.
const connModeEl = document.getElementById("connMode");
function renderConnMode() {
  if (!connModeEl) return;
  const m = cfg.device?.connection || "auto", via = live?.connected ? live.via : null;
  for (const b of connModeEl.querySelectorAll("[data-mode]")) {
    b.setAttribute("aria-checked", String(b.dataset.mode === m));
    b.classList.toggle("linked", b.dataset.mode === via);
  }
}
connModeEl?.addEventListener("click", async e => {
  const b = e.target.closest("[data-mode]"); if (!b) return;
  const prev = cfg.device?.connection || "auto", m = b.dataset.mode;
  if (m === prev) return;
  const wasClean = serialize(cfg) === savedText;
  (cfg.device ||= {}).connection = m; renderConnMode();
  try {
    await api("/api/config/patch", { method: "POST", body: JSON.stringify({ section: "device", key: "connection", value: m }) });
    if (wasClean) savedText = serialize(cfg);
    store.set("smc-draft2", JSON.stringify(cfg)); renderDirty(); renderToml();
    toast(m === "auto" ? "Auto: USB when plugged in, Bluetooth otherwise." : m === "usb" ? "USB only." : "Bluetooth only.");
  } catch (err) {
    cfg.device.connection = prev; renderConnMode(); toast(err.message);
  }
});
// current Windows output device (what the output_cycle button cycles). Flashes and toasts when it changes, from the mixer or Windows.
let lastOutput;
const shortDev = d => (d || "").replace(/\s*\((?:[^()]|\([^()]*\))*\)\s*$/, "") || d;
function renderOutput() {
  const el = document.getElementById("outPill"); if (!el) return;
  const o = live?.output;
  if (!o) { el.hidden = true; return; }
  el.hidden = false;
  document.getElementById("outText").textContent = shortDev(o);
  const ob = Object.keys(cfg.buttons || {}).find(k => cfg.buttons[k]?.action === "output_cycle");
  el.title = `Playing through ${o}.` + (ob ? ` ${C[ob]?.name || ob} switches to the next device` + (live.devices?.length ? `: ${live.devices.join(", ")}` : "") + "." : "");
  if (lastOutput !== undefined && o !== lastOutput) {
    el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
    clearTimeout(renderOutput.t); renderOutput.t = setTimeout(() => el.classList.remove("flash"), 1600);
    toast(`Output switched to ${shortDev(o)}`);
  }
  lastOutput = o;
}
// mixer battery in the top bar. Windows only refreshes the level while the mixer is on Bluetooth,
// so on USB it shows the last reading greyed out with its time.
function renderBattery() {
  const el = document.getElementById("batt"), b = live?.battery;
  if (!el) return;
  if (!b || b.level == null) { el.hidden = true; return; }
  const lvl = Math.max(0, Math.min(100, b.level));
  el.hidden = false;
  document.getElementById("battFill").style.width = lvl + "%";
  el.dataset.lvl = lvl <= 10 ? "crit" : lvl <= 25 ? "low" : "ok";
  if (b.live) delete el.dataset.stale; else el.dataset.stale = "";
  let when = "";
  if (b.time) {
    const d = new Date(b.time), today = d.toDateString() === new Date().toDateString();
    when = (today ? "" : d.toLocaleDateString([], { month: "short", day: "numeric" }) + ", ") + d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }
  const est = b.estimate;
  const left = est ? (est.hours_left >= 1 ? `~${Math.round(est.hours_left)} h left` : `~${Math.round(est.hours_left * 60)} min left`) : "";
  document.getElementById("battText").innerHTML = `<b>${lvl}%</b>` + (b.live ? (left ? ` · ${left}` : "") : when ? ` · as of ${esc(when)}` : "");
  el.title = `Mixer battery ${lvl}%. ` + (b.live ? "Live reading over Bluetooth." : `Windows only reads the battery while the mixer is on Bluetooth${when ? "; last reading " + when : ""}.`)
    + (est ? ` Draining ${est.rate}%/h, so a full charge lasts about ${est.full_hours} h (measured over ${est.based_on_h} h).` : b.live ? " Time left shows after about 30 min on Bluetooth." : "");
}
function renderConnLive() {
  const note = document.getElementById("liveNote");
  const mt = document.getElementById("monTbl"), stb = document.getElementById("sesTbl"), dt = document.getElementById("devTbl");
  if (!live) { note.hidden = false; mt.hidden = stb.hidden = dt.hidden = true; return; }
  const bt = live.bluetooth || {};
  note.textContent = `Updated ${live.updated?.split("T")[1] || ""}. Bridge ${live.connected ? "is connected to " + live.connected + (live.via ? (live.via === "usb" ? " over USB" : "") : "") : "can't find the mixer"}.`
    + (bt.paired ? (bt.available ? " Bluetooth takes over when the USB cable is out." : " Bluetooth fallback is off: " + (bt.note || "") + ".") : " The mixer isn't paired over Bluetooth.");
  const playing = n => [...(live.sessions || []).filter(s => s.active && s.monitor === n).map(s => s.exe.replace(/\.exe$/, "")),
    ...((live.chrome || {}).tabs || []).filter(t => t.audible && t.monitor === n).map(t => t.title)].join(", ") || "–";
  mt.tBodies[0].innerHTML = (live.monitors || []).map(m => `<tr><td>Monitor ${m.n}</td><td>${m.w}×${m.h}</td><td>${esc(monLabel(m).split(" · ").pop())}</td><td>${esc(playing(m.n))}</td></tr>`).join("");
  // Windows keeps a level per app for each output device. One left at 0% or muted makes the app silent on that output.
  const winLevel = s => (s.volume == null ? "–" : pct(s.volume) + (s.muted ? ", muted" : ""))
    + ((s.silent_on || []).length ? ` · silent on ${s.silent_on.map(shortDev).join(", ")}` : "");
  stb.tBodies[0].innerHTML = (live.sessions || []).map(s => `<tr><td>${esc(s.exe)}</td><td>${s.active ? "playing" : "quiet"}</td><td>${esc(winLevel(s))}</td><td>${s.monitor ? "Monitor " + s.monitor : s.monitor === 0 ? "several monitors, skipped by monitor faders" : "no window"}</td></tr>`).join("");
  dt.tBodies[0].innerHTML = (live.devices || []).map(d => `<tr><td>${esc(d)}</td></tr>`).join("");
  const ch = live.chrome || {}, cn = document.getElementById("chromeNote"), tt = document.getElementById("tabTbl");
  if (!ch.connected) {
    cn.textContent = "The SMC Tab Volume extension isn't connected. Run install_extension.ps1 in the smc-mixer folder once to load it into Chrome. If it's already loaded, make sure Chrome is open.";
    tt.hidden = true;
  } else {
    cn.textContent = `Extension connected in ${(ch.browsers || ["Chrome"]).join(" and ")}. Playing, showing and mixer-controlled tabs:`;
    const how = t => t.mode === "capture" ? "capture mode" : t.found === 0 && t.audible && t.vol !== 1 ? "can't reach, click the extension icon" : "in page";
    tt.tBodies[0].innerHTML = (ch.tabs || []).map(t => `<tr><td>${esc((t.audible ? "♪ " : "") + (t.title || "Untitled") + ((ch.browsers || []).length > 1 && t.browser ? ` (${t.browser})` : ""))}</td><td>${t.monitor || "–"}</td><td>${pct(t.vol ?? 1)}</td><td>${how(t)}</td></tr>`).join("");
    tt.hidden = false;
  }
  mt.hidden = stb.hidden = dt.hidden = false;
}

/* ---------- monitor layout drawn from the bridge's real monitor rectangles ---------- */
let monCache = (() => { try { return JSON.parse(store.get("smc-mons") || "null"); } catch { return null; } })();
function renderMonMaps() {
  if (live?.monitors?.length) { monCache = live.monitors; store.set("smc-mons", JSON.stringify(monCache)); }
  const html = monCache?.length ? monSVG(monCache) : `<p class="hint">Your layout appears here once the page has read it from your PC.</p>`;
  document.querySelectorAll("[data-monmap]").forEach(el => { el.innerHTML = html; });
}
function monSVG(ms) {
  const x0 = Math.min(...ms.map(m => m.x)), y0 = Math.min(...ms.map(m => m.y));
  const x1 = Math.max(...ms.map(m => m.x + m.w)), y1 = Math.max(...ms.map(m => m.y + m.h));
  const W = 560, s = (W - 8) / (x1 - x0), H = Math.round((y1 - y0) * s + 8);
  const selN = stripN(selected), selT = getStrip(selN)?.target || get(selected)?.target || "";
  return `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Monitor layout">${ms.map(m => {
    const x = 4 + (m.x - x0) * s + 3, y = 4 + (m.y - y0) * s + 3, w = m.w * s - 6, h = m.h * s - 6;
    const faders = [];
    for (let n = 1; n <= 8; n++) if (getStrip(n)?.target === `monitor:${m.n}`) faders.push(n);
    const ctrl = faders.flatMap(n => live?.strips?.[n]?.controls || []);
    const playing = ctrl.length ? ctrl : [...(live?.sessions || []).filter(z => z.active && z.monitor === m.n).map(z => z.exe.replace(/\.exe$/, "")),
      ...((live?.chrome || {}).tabs || []).filter(t => t.audible && t.monitor === m.n).map(t => t.title)];
    const shortList = playing.map(x => x.length > 34 ? x.slice(0, 33) + "…" : x).join(", ");
    const hit = selT === `monitor:${m.n}`;
    const cx = x + w / 2, cy = y + h / 2;
    return `<g><rect class="scr${hit ? " hit" : ""}" x="${x}" y="${y}" width="${w}" height="${h}" rx="6"/>
      <text class="num" x="${cx}" y="${cy + 4}" text-anchor="middle">${m.n}</text>
      <text class="lbl f" x="${cx}" y="${cy + 24}" text-anchor="middle">${faders.length ? "Fader " + faders.join(", ") : ""}</text>
      <text class="lbl" x="${cx}" y="${cy + 40}" text-anchor="middle">${esc(shortList || (live ? "nothing playing" : ""))}</text>
      <text class="lbl" x="${x + 8}" y="${y + 16}">${m.w}×${m.h}${m.primary ? " · main" : ""}</text></g>`;
  }).join("")}</svg>`;
}
btnLoad.onclick = loadFromPC;
btnSave.onclick = () => saveToPC(false);
document.addEventListener("keydown", e => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); saveToPC(false); } });
const btnAuto = document.getElementById("btnAuto");
btnAuto.setAttribute("aria-pressed", String(autosave));
btnAuto.onclick = () => {
  autosave = !autosave; store.set("smc-autosave", autosave ? "on" : "off");
  btnAuto.setAttribute("aria-pressed", String(autosave));
  if (autosave) scheduleSave();
};
// restart the bridge (the watcher starts a fresh one), wait for it to answer again, then reload the page
let restarting = false;
async function restartBridge() {
  if (restarting) return;
  restarting = true;
  document.querySelectorAll("#btnRestartTop, #btnRestart").forEach(b => { b.disabled = true; });
  status("busy", "Restarting", "Restarting the bridge");
  try { await api("/api/restart", { method: "POST", body: "{}" }); } catch (e) { /* it may already be gone */ }
  await new Promise(r => setTimeout(r, 1500));
  for (let i = 0; i < 40; i++) {
    try {
      const r = await fetch("/api/status", { cache: "no-store" });
      if (r.ok) {
        try { sessionStorage.setItem("smc-ui", JSON.stringify({ selected, view: currentView })); } catch {}
        location.reload(); return;
      }
    } catch {}
    await new Promise(r => setTimeout(r, 500));
  }
  restarting = false;
  document.querySelectorAll("#btnRestartTop, #btnRestart").forEach(b => { b.disabled = false; });
  status("bad", "Bridge didn't come back", "The bridge didn't restart within 20 seconds.");
  banner("The bridge didn't come back within 20 seconds. Double-click the SMC Launcher shortcut on your desktop to start it, or check smc_crash.log in the smc-mixer folder.", "bad");
}
document.getElementById("btnRestartTop").onclick = restartBridge;
document.getElementById("btnResetVol").onclick = async (ev) => {
  const b = ev.currentTarget; b.disabled = true;
  try {
    const r = await api("/api/reset", { method: "POST", body: "{}" });
    const res = r.result || r;
    const tabs = res.chrome ? `, ${res.tabs} tab${res.tabs === 1 ? "" : "s"}` : " (Chrome extension not connected, tabs skipped)";
    toast(`Volumes reset: ${res.apps.length} app${res.apps.length === 1 ? "" : "s"}${tabs} back to 100%, unmuted.`);
  } catch (e) { toast(e.message); }
  finally { b.disabled = false; }
};
document.getElementById("btnRestart").onclick = restartBridge;
document.getElementById("btnLog").onclick = async () => {
  const box = document.getElementById("logBox");
  try { const { lines } = await api("/api/log?lines=60"); box.textContent = lines.join("\n"); box.hidden = false; box.scrollTop = box.scrollHeight; }
  catch (e) { toast(e.message); }
};

/* ---------- for voice.js ---------- */
window.SMC = { api, esc, toast, select, changed, legend, get cfg() { return cfg; }, get live() { return live; }, get selected() { return selected; }, get view() { return currentView; }, controls: C, editor: ed, editorHome: ed.parentNode, editorNext: ed.nextElementSibling };

/* ---------- boot ---------- */
buildDevice(); portIn.value = cfg.device?.port_match || "SMC-Mixer";
suppressSave = true; changed(); suppressSave = false;
let restore = null;
try { restore = JSON.parse(sessionStorage.getItem("smc-ui") || "null"); sessionStorage.removeItem("smc-ui"); } catch {}
select(restore?.selected && C[restore.selected] ? restore.selected : "fader1");
if (restore?.view) document.querySelector(`[data-view="${restore.view}"]`)?.click();
status("busy", "Connecting", "Connecting to the bridge");
loadFromPC().then(startLive);

})();
